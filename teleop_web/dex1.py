"""Standalone HTTPS console. No arm, camera, chassis or startup motion."""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import ssl
import time

from aiohttp import web, WSMsgType

from teleop.robot_control.dex1 import Dex1, SIDES, TRAVEL, MAX_AGE

STATIC = Path(__file__).parent / "dex1_ui"
LOG = logging.getLogger(__name__)


class Console:
    def __init__(self, device, key, clock=time.monotonic):
        self.device, self.key, self.clock = device, key, clock
        self.transport = getattr(device.io, "transport", "external")
        self.owner = None
        self.mode = None
        self.selected = ()
        self.deadline = 0
        self.active = False
        self.reason = ""

    def release(self, reason=""):
        self.owner, self.mode, self.selected = None, None, ()
        self.active = False
        self.reason = reason
        self.device.release()

    @property
    def blocked(self):
        return getattr(self.device.io, "blocked", "")

    def check(self):
        if self.owner is None:
            return
        feedback = self.device.snapshot()
        if self.blocked:
            self.release(self.blocked)
        elif any(not feedback[s]["online"] for s in self.selected):
            self.release("反馈中断，请检查设备后重新接管")
        elif self.clock() >= self.deadline:
            self.release("控制超时，已停止发送，请重新接管")

    def handle(self, client, msg):
        self.check()
        op = msg.get("op")
        if op == "claim":
            if not hmac.compare_digest(str(msg.get("key", "")).encode(), self.key.encode()):
                raise ValueError("控制码不正确")
            if self.owner is not None:
                raise ValueError("控制权已被占用")
            if self.blocked:
                raise ValueError(self.blocked)
            if self.transport == "g1d-internal" and msg.get("confirm_internal") is not True:
                raise ValueError("请确认整机空闲且夹爪周围安全")
            side, mode = msg.get("side"), msg.get("mode")
            if side not in (*SIDES, "both") or mode not in ("manual", "xr"):
                raise ValueError("控制模式或侧别无效")
            selected = SIDES if side == "both" else (side,)
            if not all(self.device.snapshot()[s]["online"] for s in selected):
                raise ValueError("所选夹爪没有有效反馈，无法接管")
            self.device.acquire(selected)
            if not all(self.device.snapshot()[s]["online"] for s in selected):
                self.device.release()
                raise ValueError("接管期间反馈中断，请重试")
            self.owner, self.mode, self.selected = client, mode, selected
            self.reason = ""
            self.deadline = self.clock() + 60
            return
        if self.owner is None or self.owner != client:
            raise ValueError("未接管夹爪")
        if op == "release":
            self.release()
            return
        if op == "stop":
            self.device.step({})
            self.active = False
            self.deadline = self.clock() + 60
            return
        targets = msg.get("targets")
        if (op != self.mode or not isinstance(targets, dict) or not targets
                or not targets.keys() <= set(self.selected)):
            raise ValueError("无效控制请求")
        if self.transport == "g1d-internal":
            self.device.io.poll()
            self.check()
            if self.owner != client:
                raise ValueError(self.reason)
        self.device.step(targets)
        self.active = True
        self.deadline = self.clock() + MAX_AGE

    def status(self, client):
        self.check()
        return dict(mine=self.owner == client, occupied=self.owner is not None, mode=self.mode,
                    transport=self.transport, blocked=self.blocked,
                    voltage=getattr(self.device.io, "voltage", {}),
                    active=self.active, feedback=self.device.snapshot(), travel=TRAVEL,
                    reason=self.reason, sides=self.selected)

    async def socket(self, request):
        if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(max_msg_size=1024, compress=False, heartbeat=5)
        await ws.prepare(request)
        client = object()
        pending = {}
        error = ""

        async def feedback():
            # A new challenge is issued on every sample. Reject queued commands
            # and replay, including after a release/reacquire on the same socket.
            nonlocal error
            while not ws.closed:
                now = self.clock()
                for old in list(pending):
                    if now - pending[old] >= MAX_AGE:
                        del pending[old]
                nonce = secrets.token_hex(8)
                pending[nonce] = now
                packet = dict(**self.status(client), nonce=nonce, error=error)
                error = ""
                await asyncio.wait_for(ws.send_json(packet), 1)
                await asyncio.sleep(.032 if self.owner == client else .2)

        stream = asyncio.create_task(feedback())
        try:
            async for frame in ws:
                if frame.type != WSMsgType.TEXT:
                    break
                try:
                    msg = json.loads(frame.data)
                    if not isinstance(msg, dict):
                        raise ValueError("格式无效")
                    if msg.get("op") not in ("stop", "release", "claim"):
                        stamp = pending.pop(str(msg.get("nonce", "")), None)
                        if stamp is None or self.clock() - stamp >= MAX_AGE:
                            raise ValueError("指令超时或重复，请重新接管")
                        # Only accept commands newer than the last processed one.
                        for key in list(pending):
                            if pending[key] <= stamp:
                                del pending[key]
                    else:
                        pending.clear()
                    self.handle(client, msg)
                except (ValueError, RuntimeError, TypeError, OverflowError) as exc:
                    if self.owner == client:
                        self.release()
                    error = str(exc)[:160]
                except Exception:
                    LOG.exception("Dex1 control error")
                    if self.owner == client:
                        self.release()
                    error = "DDS 通信异常，已停止发送"
        finally:
            if self.owner == client:
                self.release("客户端断开，已停止发送")
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)
        return ws


def make_app(console):
    app = web.Application(client_max_size=1024)

    async def asset(request):
        name = request.path.lstrip("/") or "index.html"
        if name not in ("index.html", "gripper.css", "gripper.js"):
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name, headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; connect-src 'self' wss:; base-uri 'none'",
        })

    async def watchdog(app):
        async def run():
            while True:
                await asyncio.sleep(.02)
                if console.transport == "g1d-internal":
                    try:
                        console.device.io.poll()
                    except Exception:
                        console.release("本体 DDS 读取异常，已停止发送")
                        LOG.exception("G1-D state read failed")
                        await asyncio.sleep(1)
                console.check()
        task = asyncio.create_task(run())
        yield
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        console.device.close()

    app.cleanup_ctx.append(watchdog)
    async def diagnostic(request):
        # This indicates presence only. Never open a serial port or start a driver.
        if console.transport == "g1d-internal":
            from teleop.robot_control.dex1_internal import MOTORS
            return web.json_response(dict(transport=console.transport, source="rt/lowstate",
                                          motors=MOTORS, blocked=console.blocked,
                                          feedback=console.device.snapshot(), voltage=console.device.io.voltage,
                                          occupied=console.owner is not None),
                                     headers={"Cache-Control": "no-store"})
        serial = any(any(Path("/dev").glob(pattern)) for pattern in ("ttyUSB*", "ttyCH343USB*"))
        return web.json_response({"serial_present": serial}, headers={"Cache-Control": "no-store"})

    app.router.add_get("/api/diagnostic", diagnostic)
    app.router.add_get("/ws", console.socket)
    app.router.add_get("/{name:.*}", asset)
    return app


def control_key(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_urlsafe(12) + "\n")
    key = path.read_text().strip()
    if len(key) < 12 or path.stat().st_mode & 0o077:
        raise ValueError("控制码长度至少 12 位，文件权限应为 600")
    return key


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", default="eth0")
    parser.add_argument("--transport", choices=("external", "g1d-internal"),
                        default=os.environ.get("DEX1_TRANSPORT", "external"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18091)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--control-file", type=Path, default=Path.home() / ".config/eai-teleop/dex1.key")
    args = parser.parse_args()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(args.cert, args.key)
    key = control_key(args.control_file)
    from teleop.robot_control.dex1 import init_dds
    init_dds(args.interface)
    io = None
    if args.transport == "g1d-internal":
        from teleop.robot_control.dex1_internal import InternalDex1
        io = InternalDex1()
    web.run_app(make_app(Console(Dex1(io=io), key)), host=args.host, port=args.port,
                ssl_context=tls, access_log=None, shutdown_timeout=2)


if __name__ == "__main__":
    main()
