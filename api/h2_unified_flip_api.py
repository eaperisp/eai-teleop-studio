#!/usr/bin/env python3
"""Flip API v1 adapter for the Orin Handcart job service.

This is a control-plane-only gateway. It never sends q/dq/tau and it does not
replace the existing switch/VLA services on the robot box.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


RIGHT_TASKS = {
    "counterclockwise": "left",
    "clockwise": "right",
}
TERMINAL_DOWNSTREAM = {"DONE", "FAILED", "PAUSED", "CANCELED"}


@dataclass
class FlipTask:
    state: str = "idle"
    task_id: str | None = None
    hand: str | None = None
    task: str | None = None
    retries: int = 3
    attempt: int = 0
    downstream_job_id: str | None = None
    result: dict[str, object] | None = None
    started_at: float | None = None
    finished_at: float | None = None
    log: list[str] = field(default_factory=list)


class FlipCoordinator:
    def __init__(self, orin_url: str, state_file: str | Path) -> None:
        self.orin_url = str(orin_url).rstrip("/")
        self.state_file = Path(state_file)
        # This is a private control-plane hop on the robot LAN.  The robot box
        # may export HTTP_PROXY for Internet access; urllib would otherwise
        # route the Orin request through that proxy unless every deployed Orin
        # address is kept in NO_PROXY.  Never proxy robot-control traffic.
        self.opener = build_opener(ProxyHandler({}))
        self.lock = threading.RLock()
        self.task = FlipTask()
        self.abort_requested = threading.Event()
        self._load()

    def _load(self) -> None:
        try:
            document = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return
        if not isinstance(document, dict):
            return
        allowed = set(FlipTask.__dataclass_fields__)
        values = {key: value for key, value in document.items() if key in allowed}
        try:
            restored = FlipTask(**values)
        except TypeError:
            return
        if restored.state in {"starting", "running"}:
            restored.state = "done"
            restored.finished_at = time.time()
            restored.result = self._result(
                False, "DISPATCH_ERROR", "统一接口重启，原任务状态无法继续"
            )
        self.task = restored

    def _save_locked(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        temporary.write_text(
            json.dumps(asdict(self.task), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self.state_file)

    @staticmethod
    def _result(ok: bool, code_name: str, message: str, **detail: object) -> dict[str, object]:
        codes = {
            "SUCCESS": 0,
            "NOT_IMPLEMENTED": 1,
            "EXEC_FAILED": 7,
            "VERIFY_FAILED": 8,
            "ABORTED": 9,
            "DISPATCH_ERROR": -1,
        }
        return {
            "ok": bool(ok),
            "code": codes.get(code_name, -1),
            "code_name": code_name,
            "message": str(message),
            "detail": detail,
        }

    def _append_locked(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.task.log = [*self.task.log[-199:], f"[{stamp}] {message}"]

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            document = asdict(self.task)
        return {"ok": True, **document}

    def start(self, hand: str, task: str, retries: int) -> dict[str, object]:
        normalized_hand = str(hand).strip().lower()
        normalized_task = str(task).strip().lower()
        attempts = int(retries)
        if attempts < 1 or attempts > 20:
            raise ValueError("retries must be 1..20")
        if normalized_hand != "right" or normalized_task not in RIGHT_TASKS:
            raise NotImplementedError(
                "this additive adapter currently handles only right + "
                "counterclockwise/clockwise; existing left service is unchanged"
            )
        with self.lock:
            if self.task.state in {"starting", "running"}:
                raise RuntimeError("已有任务在执行")
            task_id = uuid.uuid4().hex
            self.task = FlipTask(
                state="starting",
                task_id=task_id,
                hand=normalized_hand,
                task=normalized_task,
                retries=attempts,
                started_at=time.time(),
            )
            self.abort_requested.clear()
            self._save_locked()
        threading.Thread(
            target=self._run, args=(task_id,), name=f"flip-{task_id[:8]}", daemon=True
        ).start()
        return {"ok": True, "task_id": task_id}

    def abort(self) -> dict[str, object]:
        with self.lock:
            if self.task.state not in {"starting", "running"}:
                raise RuntimeError("没有正在执行的任务")
            self.abort_requested.set()
            job_id = self.task.downstream_job_id
            task_id = self.task.task_id
            self._append_locked("收到终止请求")
            self._save_locked()
        if job_id:
            try:
                self._post(f"/v1/handcart/jobs/{job_id}/terminate", None)
            except Exception as error:  # worker will retry/observe the state
                with self.lock:
                    self._append_locked(f"下游终止请求暂未确认：{error}")
                    self._save_locked()
        return {"ok": True, "task_id": task_id, "state": "running"}

    def _request(self, path: str, body: dict[str, object] | None = None) -> dict[str, object]:
        request = Request(
            self.orin_url + path,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="GET" if body is None else "POST",
        )
        try:
            with self.opener.open(request, timeout=10.0) as response:
                document = json.load(response)
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Orin HTTP {error.code}: {detail}") from error
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise RuntimeError(f"Orin unavailable: {error}") from error
        if not isinstance(document, dict):
            raise RuntimeError("Orin returned a non-object response")
        return document

    def _post(self, path: str, body: dict[str, object] | None) -> dict[str, object]:
        # Empty POST still needs an object so urllib does not turn it into GET.
        return self._request(path, {} if body is None else body)

    def _finish(self, task_id: str, result: dict[str, object]) -> None:
        with self.lock:
            if self.task.task_id != task_id:
                return
            self.task.state = "done"
            self.task.finished_at = time.time()
            self.task.result = result
            self._save_locked()

    def _run(self, task_id: str) -> None:
        try:
            for attempt in range(1, self.task.retries + 1):
                if self.abort_requested.is_set():
                    self._finish(task_id, self._result(False, "ABORTED", "任务已终止"))
                    return
                with self.lock:
                    if self.task.task_id != task_id:
                        return
                    self.task.state = "running"
                    self.task.attempt = attempt
                    self.task.downstream_job_id = None
                    self._append_locked(f"开始第 {attempt}/{self.task.retries} 次完整作业")
                    motor_action = RIGHT_TASKS[str(self.task.task)]
                    self._save_locked()
                created = self._post(
                    "/v1/handcart/jobs",
                    {"process_restart": False, "motor_action": motor_action},
                )
                job_id = str(created.get("job_id", ""))
                if not job_id:
                    raise RuntimeError(f"Orin did not return job_id: {created}")
                with self.lock:
                    self.task.downstream_job_id = job_id
                    self._append_locked(f"Orin job_id={job_id}")
                    self._save_locked()

                abort_sent = False
                while True:
                    if self.abort_requested.is_set() and not abort_sent:
                        self._post(f"/v1/handcart/jobs/{job_id}/terminate", None)
                        abort_sent = True
                    downstream = self._request(f"/v1/handcart/jobs/{job_id}")
                    state = str(downstream.get("state", ""))
                    if state in TERMINAL_DOWNSTREAM:
                        break
                    time.sleep(0.5)

                if self.abort_requested.is_set() or state == "CANCELED":
                    self._finish(task_id, self._result(False, "ABORTED", "任务已终止"))
                    return
                if state == "DONE":
                    self._finish(
                        task_id,
                        self._result(
                            True,
                            "SUCCESS",
                            "手车电机任务完成",
                            attempt=attempt,
                            downstream_job_id=job_id,
                        ),
                    )
                    return
                if state == "FAILED" and attempt < self.task.retries:
                    with self.lock:
                        self._append_locked("本次失败，进入下一次完整作业")
                        self._save_locked()
                    continue
                error = downstream.get("error")
                code_name = "VERIFY_FAILED" if state == "FAILED" else "EXEC_FAILED"
                self._finish(
                    task_id,
                    self._result(
                        False,
                        code_name,
                        "重试次数已耗尽" if state == "FAILED" else "作业暂停或执行失败",
                        attempt=attempt,
                        downstream_state=state,
                        downstream_error=error,
                        downstream_job_id=job_id,
                    ),
                )
                return
        except Exception as error:
            self._finish(
                task_id,
                self._result(False, "DISPATCH_ERROR", f"转发失败：{type(error).__name__}: {error}"),
            )


class Handler(BaseHTTPRequestHandler):
    coordinator: FlipCoordinator

    def _json(self, status: int, document: dict[str, object]) -> None:
        data = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict[str, object]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 65536:
            raise ValueError("request body must be a JSON object")
        document = json.loads(self.rfile.read(length))
        if not isinstance(document, dict):
            raise ValueError("request body must be a JSON object")
        return document

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/task/status":
            self._json(HTTPStatus.OK, self.coordinator.snapshot())
        else:
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.rstrip("/")
        try:
            if path == "/task/abort":
                self._json(HTTPStatus.OK, self.coordinator.abort())
                return
            if path != "/task/flip":
                self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            body = self._body()
            unexpected = set(body) - {"hand", "task", "retries"}
            if unexpected:
                raise ValueError(f"unexpected fields: {sorted(unexpected)}")
            result = self.coordinator.start(
                str(body.get("hand", "")),
                str(body.get("task", "")),
                int(body.get("retries", 3)),
            )
            self._json(HTTPStatus.OK, result)
        except NotImplementedError as error:
            self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": str(error)})
        except RuntimeError as error:
            snapshot = self.coordinator.snapshot()
            self._json(
                HTTPStatus.CONFLICT,
                {**snapshot, "ok": False, "error": str(error)},
            )
        except ValueError as error:
            self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"ok": False, "error": str(error)})

    def log_message(self, _format: str, *_args: object) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("FLIP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=17001)
    parser.add_argument(
        "--orin-url",
        default=os.environ.get("FLIP_ORIN_URL"),
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get(
            "FLIP_STATE_FILE", str(Path(__file__).resolve().parents[1] / "logs/app/unified_flip_state.json")
        ),
    )
    args = parser.parse_args()
    if not args.orin_url:
        parser.error("Set FLIP_ORIN_URL or provide --orin-url for this H2")
    coordinator = FlipCoordinator(args.orin_url, args.state_file)
    Handler.coordinator = coordinator
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
