#!/usr/bin/env python3
"""Local web adapter for the da_worker Python API."""

from __future__ import annotations

import argparse
import json
import mimetypes
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

WEB_ROOT = Path(__file__).resolve().parent
REPOSITORY_ROOT = WEB_ROOT.parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT / "src"))

import da_worker as dw  # noqa: E402


RUNS_ROOT = WEB_ROOT / ".runs"
MAX_REQUEST_BYTES = 100 * 1024 * 1024
MAX_FILES = 50
MAX_QUESTION_CHARS = 20_000
DEFAULT_MAX_ACTIONS = 8
MAX_ACTIONS = 24
EXECUTION_TIMEOUT_SECONDS = 60.0


class RequestError(ValueError):
    """An invalid browser request."""


@dataclass(frozen=True, slots=True)
class UploadedFile:
    """One file read from a multipart request."""

    name: str
    content: bytes


class RunJob:
    """Thread-safe event buffer for one worker run."""

    def __init__(
        self,
        run_id: str,
        question: str,
        file_names: tuple[str, ...],
        max_actions: int,
    ) -> None:
        self.run_id = run_id
        self.question = question
        self.file_names = file_names
        self.max_actions = max_actions
        self.events: list[dict[str, Any]] = []
        self.terminal = False
        self.started_at = time.monotonic()
        self.condition = threading.Condition()
        self.thread: threading.Thread | None = None

    def emit(
        self,
        kind: str,
        title: str,
        detail: str = "",
        *,
        index: int | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        """Append and notify listeners of a non-terminal event."""

        with self.condition:
            self.events.append(
                self._event(
                    kind,
                    title,
                    detail,
                    index=index,
                    data=data,
                )
            )
            self.condition.notify_all()

    def finish(
        self,
        kind: str,
        title: str,
        detail: str = "",
        *,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        """Append the terminal event and wake all listeners."""

        with self.condition:
            event = self._event(kind, title, detail, data=data)
            event["terminal"] = True
            self.events.append(event)
            self.terminal = True
            self.condition.notify_all()

    def snapshot(self, after: int) -> tuple[list[dict[str, Any]], bool]:
        """Return events newer than ``after`` and the terminal state."""

        with self.condition:
            return (
                [dict(event) for event in self.events if event["seq"] > after],
                self.terminal,
            )

    def wait_for_events(self, timeout: float = 15.0) -> None:
        """Wait briefly for new events without spinning."""

        with self.condition:
            if not self.terminal:
                self.condition.wait(timeout)

    def _event(
        self,
        kind: str,
        title: str,
        detail: str,
        *,
        index: int | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "seq": len(self.events) + 1,
            "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "elapsed": round(time.monotonic() - self.started_at, 2),
            "kind": kind,
            "title": title,
            "detail": detail,
            "terminal": False,
        }
        if index is not None:
            event["index"] = index
        if data:
            event["data"] = dict(data)
        return event


class JobStore:
    """In-memory registry for active and completed runs."""

    def __init__(self) -> None:
        self._jobs: dict[str, RunJob] = {}
        self._lock = threading.Lock()

    def add(self, job: RunJob) -> None:
        with self._lock:
            self._jobs[job.run_id] = job

    def get(self, run_id: str) -> RunJob | None:
        with self._lock:
            return self._jobs.get(run_id)


class ObservedGenerator:
    """Expose generator decisions as live UI events."""

    def __init__(self, generator: dw.Generator, job: RunJob) -> None:
        self._generator = generator
        self._job = job

    def next_action(self, **context: Any) -> dw.Action:
        history = context.get("history", ())
        index = len(history) + 1
        self._job.emit(
            "thinking",
            "Thinking about the next move",
            f"Loop {index}: asking DeepSeek for one structured action.",
            index=index,
        )
        try:
            action = self._generator.next_action(**context)
        except dw.ActionFormatError as exc:
            self._job.emit(
                "warning",
                "Invalid model action",
                str(exc),
                index=index,
            )
            raise
        except Exception as exc:
            self._job.emit(
                "warning",
                "The model did not return an action",
                _safe_error(exc),
                index=index,
            )
            raise

        action_data = action.to_dict()
        self._job.emit(
            "action",
            action.plan,
            _action_label(action),
            index=index,
            data={"action": action_data},
        )
        return action


class ObservedExecutor:
    """Expose executor calls and observations as live UI events."""

    def __init__(self, executor: dw.Executor, job: RunJob) -> None:
        self._executor = executor
        self._job = job

    def execute(
        self,
        action: dw.RunPythonAction | dw.RunSkillAction,
        *,
        workspace: Path,
    ) -> dw.ExecutionResult:
        action_data = action.to_dict()
        self._job.emit(
            "executing",
            _execution_title(action),
            action.plan,
            data={"action": action_data},
        )
        try:
            result = self._executor.execute(action, workspace=workspace)
        except Exception as exc:
            self._job.emit(
                "warning",
                "Execution failed before it could start",
                _safe_error(exc),
                data={"action": action_data},
            )
            raise

        result_data = result.to_dict()
        self._job.emit(
            "observation",
            "Execution completed" if result.ok else "Execution returned an error",
            _execution_summary(result),
            data={"action": action_data, "result": result_data},
        )
        return result


JOBS = JobStore()


def _safe_error(exc: Exception) -> str:
    message = " ".join(str(exc).split())
    return message[:800] or type(exc).__name__


def _action_label(action: dw.Action) -> str:
    if isinstance(action, dw.RunPythonAction):
        return "Python action prepared."
    if isinstance(action, dw.RunSkillAction):
        return f"Skill tool selected: {action.tool}"
    return "Candidate answer prepared for review."


def _execution_title(action: dw.RunPythonAction | dw.RunSkillAction) -> str:
    if isinstance(action, dw.RunPythonAction):
        return "Running Python"
    return f"Running {action.tool}"


def _execution_summary(result: dw.ExecutionResult) -> str:
    if result.timed_out:
        return "Timed out."
    status = "Success" if result.ok else "Failed"
    code = "unknown" if result.exit_code is None else result.exit_code
    output_size = len(result.stdout) + len(result.stderr)
    return f"{status} · exit {code} · {output_size:,} output characters"


def _configuration() -> tuple[dw.DeepSeekConfig | None, str | None]:
    try:
        return dw.DeepSeekConfig.from_env(), None
    except Exception as exc:
        return None, _safe_error(exc)


def _parse_multipart(
    content_type: str, body: bytes
) -> tuple[dict[str, str], list[UploadedFile]]:
    if not content_type.lower().startswith("multipart/form-data"):
        raise RequestError("expected multipart/form-data")
    envelope = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
            "utf-8"
        )
        + body
    )
    message = BytesParser(policy=policy.default).parsebytes(envelope)
    if not message.is_multipart():
        raise RequestError("malformed multipart request")

    fields: dict[str, str] = {}
    files: list[UploadedFile] = []
    for part in message.iter_parts():
        if part.get_content_disposition() != "form-data":
            continue
        field_name = part.get_param("name", header="content-disposition")
        if not isinstance(field_name, str):
            continue
        payload = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        if filename is not None:
            if field_name == "files":
                files.append(UploadedFile(name=filename, content=payload))
            continue
        try:
            fields[field_name] = payload.decode(part.get_content_charset() or "utf-8")
        except (LookupError, UnicodeDecodeError) as exc:
            raise RequestError(f"field {field_name!r} is not valid UTF-8") from exc

    return fields, files


def _validate_form(
    fields: Mapping[str, str], files: list[UploadedFile]
) -> tuple[str, int]:
    question = fields.get("question", "").strip()
    if not question:
        raise RequestError("question must not be empty")
    if len(question) > MAX_QUESTION_CHARS:
        raise RequestError(
            f"question must be at most {MAX_QUESTION_CHARS:,} characters"
        )
    if not files:
        raise RequestError("select at least one file")
    if len(files) > MAX_FILES:
        raise RequestError(f"select at most {MAX_FILES} files")

    raw_limit = fields.get("max_actions", str(DEFAULT_MAX_ACTIONS)).strip()
    try:
        max_actions = int(raw_limit)
    except ValueError as exc:
        raise RequestError("max_actions must be an integer") from exc
    if not 1 <= max_actions <= MAX_ACTIONS:
        raise RequestError(f"max_actions must be between 1 and {MAX_ACTIONS}")
    return question, max_actions


def _safe_filename(raw_name: str, used: set[str]) -> str:
    name = Path(raw_name.replace("\\", "/")).name.strip()
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", name)
    if not name or name in {".", ".."}:
        name = "file"
    if len(name) > 180:
        suffix = Path(name).suffix[:20]
        name = name[: 180 - len(suffix)] + suffix

    candidate = name
    stem = Path(name).stem
    suffix = Path(name).suffix
    number = 2
    while candidate.casefold() in used:
        candidate = f"{stem} ({number}){suffix}"
        number += 1
    used.add(candidate.casefold())
    return candidate


def _write_uploads(upload_dir: Path, files: list[UploadedFile]) -> tuple[str, ...]:
    upload_dir.mkdir(parents=True, exist_ok=False)
    used: set[str] = set()
    names: list[str] = []
    for upload in files:
        filename = _safe_filename(upload.name, used)
        try:
            (upload_dir / filename).write_bytes(upload.content)
        except OSError as exc:
            raise RequestError(f"could not store uploaded file: {filename}") from exc
        names.append(filename)
    return tuple(names)


def _run_job(
    job: RunJob,
    config: dw.DeepSeekConfig,
    dataset_dir: Path,
    workspace: Path,
) -> None:
    try:
        job.emit(
            "phase",
            "Preparing the workspace",
            f"Copying {len(job.file_names)} file(s) into an isolated run directory.",
            data={"files": list(job.file_names)},
        )
        request = dw.RunRequest(
            question=job.question,
            dataset=dataset_dir,
            workspace=workspace,
            skills_dir=Path(dw.__file__).resolve().parent / "skills",
            max_actions=job.max_actions,
            timeout_seconds=EXECUTION_TIMEOUT_SECONDS,
        )
        prepared = dw.prepare_workspace(request)
        skills = dw.discover_skills(request.skills_dir)
        job.emit(
            "phase",
            "Workspace ready",
            f"Loaded {len(skills)} skill definition(s). The action loop can begin.",
            data={
                "dataset_sha256": prepared.dataset_sha256,
                "skill_count": len(skills),
            },
        )

        generator = ObservedGenerator(
            dw.DeepSeekGenerator(dw.DeepSeekFlashClient(config)),
            job,
        )
        executor = ObservedExecutor(
            dw.DispatchingExecutor(
                dw.PythonExecutor(timeout_seconds=request.timeout_seconds),
                dw.SkillExecutor(
                    skills,
                    timeout_seconds=request.timeout_seconds,
                ),
            ),
            job,
        )
        worker = dw.DataAnalysisWorker(generator=generator, executor=executor)
        result = worker.run(request, prepared, skills)

        review = result.review.to_dict() if result.review else None
        if review:
            job.emit(
                "review",
                "Candidate answer reviewed",
                "Accepted for delivery."
                if review["accepted"]
                else "The reviewer rejected the candidate.",
                data={"review": review},
            )

        answer = ""
        if result.status is dw.RunStatus.COMPLETED and result.answer_path:
            try:
                answer = Path(result.answer_path).read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise dw.FinalizationError("could not read the final answer") from exc

        result_data = result.to_dict()
        job.finish(
            "result",
            "Analysis complete"
            if result.status is dw.RunStatus.COMPLETED
            else "Run failed",
            result.error or "The answer passed review and is ready to read.",
            data={
                "status": result_data["status"],
                "answer": answer,
                "action_count": result_data["action_count"],
                "iteration": result_data["iteration"],
                "review": review,
                "error": result_data["error"],
                "workspace": result_data["workspace"],
            },
        )
    except Exception as exc:
        message = _safe_error(exc)
        job.finish(
            "error",
            "Run stopped",
            message,
            data={"status": "failed", "error": message},
        )


class Handler(BaseHTTPRequestHandler):
    """Serve the app and its small JSON/SSE API."""

    server_version = "da-worker-web/0.1"

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/health":
            config, error = _configuration()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "configured": config is not None,
                    "model": dw.DEEPSEEK_MODEL,
                    "error": error,
                },
            )
            return

        match = re.fullmatch(r"/api/runs/([a-f0-9]+)/events", path)
        if match:
            job = JOBS.get(match.group(1))
            if job is None:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "run not found"},
                )
                return
            self._stream_events(job)
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/runs":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return

        config, config_error = _configuration()
        if config is None:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "error": "DEEPSEEK_API_KEY is not configured",
                    "detail": config_error,
                },
            )
            return

        try:
            content_length = self._content_length()
            body = self.rfile.read(content_length)
            fields, files = _parse_multipart(
                self.headers.get("Content-Type", ""),
                body,
            )
            question, max_actions = _validate_form(fields, files)
        except RequestError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        run_id = uuid.uuid4().hex[:16]
        run_root = RUNS_ROOT / run_id
        dataset_dir = run_root / "dataset"
        workspace = run_root / "workspace"
        try:
            run_root.mkdir(parents=True, exist_ok=False)
            file_names = _write_uploads(dataset_dir, files)
        except (OSError, RequestError) as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": _safe_error(exc)},
            )
            return

        job = RunJob(
            run_id=run_id,
            question=question,
            file_names=file_names,
            max_actions=max_actions,
        )
        JOBS.add(job)
        job.emit(
            "queued",
            "Run queued",
            f"{len(file_names)} file(s) ready for analysis.",
            data={"files": list(file_names)},
        )
        thread = threading.Thread(
            target=_run_job,
            args=(job, config, dataset_dir, workspace),
            name=f"da-worker-{run_id}",
            daemon=True,
        )
        job.thread = thread
        thread.start()
        self._send_json(
            HTTPStatus.ACCEPTED,
            {"run_id": run_id, "events_url": f"/api/runs/{run_id}/events"},
        )

    def _content_length(self) -> int:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise RequestError("Content-Length is required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise RequestError("invalid Content-Length") from exc
        if length <= 0:
            raise RequestError("request body must not be empty")
        if length > MAX_REQUEST_BYTES:
            raise RequestError(
                f"request is too large; limit is {MAX_REQUEST_BYTES // (1024 * 1024)} MB"
            )
        return length

    def _stream_events(self, job: RunJob) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_seq = 0
        try:
            while True:
                events, terminal = job.snapshot(last_seq)
                for event in events:
                    self._write_sse("update", event)
                    last_seq = event["seq"]
                if terminal:
                    self._write_sse("done", {"run_id": job.run_id})
                    break
                if not events:
                    job.wait_for_events()
                    if not job.snapshot(last_seq)[0]:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            self.close_connection = True

    def _write_sse(self, event_type: str, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.wfile.write(f"event: {event_type}\n".encode("ascii"))
        self.wfile.write(f"data: {encoded}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _serve_static(self, path: str) -> None:
        files = {
            "/": "index.html",
            "/index.html": "index.html",
            "/app.js": "app.js",
            "/styles.css": "styles.css",
        }
        filename = files.get(path)
        if filename is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        file_path = WEB_ROOT / filename
        try:
            content = file_path.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content_type = mimetypes.guess_type(file_path.name)[0] or "text/plain"
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
        }:
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; "
            "base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(content)

    def _send_json(self, status: HTTPStatus, payload: Mapping[str, Any]) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, message_format: str, *args: Any) -> None:
        if args and str(args[1]).startswith("2"):
            return
        super().log_message(message_format, *args)


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve the da_worker web UI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    RUNS_ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"da_worker web: http://{args.host}:{args.port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
