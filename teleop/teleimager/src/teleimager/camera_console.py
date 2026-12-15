"""Optional HTTPS console. Camera handles remain owned by their capture threads."""
import asyncio
from collections import deque
import hmac
import logging
import os
from pathlib import Path
import secrets
import threading
import time

from aiohttp import web
import cv2

from .camera_info import identify
from .modes import STATE_DIR, camera_modes, mode_of, valid_mode

log = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("console")
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def management_token(directory=STATE_DIR):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "management.token"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    except FileExistsError:
        pass
    token = path.read_text(encoding="ascii").strip()
    if len(token) < 32 or path.stat().st_mode & 0o077:
        raise ValueError("management.token requires a private token and permissions 0600")
    return token


class Channel:
    def __init__(self, cfg, default, rgbd):
        self.cfg = cfg
        self.identity = {}
        self.depth_enabled = bool(rgbd or cfg.get("enable_depth"))
        self.default = default
        self.modes = []
        self.pending = None
        self.failed = False
        self.times = deque(maxlen=31)
        self.frame = None

    def online(self):
        return bool(self.times and time.monotonic() - self.times[-1] < 2.5)

    def describe(self, name):
        online = self.online()
        fps = 0
        if online and len(self.times) > 1:
            fps = (len(self.times) - 1) / max(1e-6, self.times[-1] - self.times[0])
        # Hardware type and the enabled streams are independent (e.g. RGB-only D435).
        kind = "binocular" if self.cfg.get("binocular") else "monocular"
        if self.depth_enabled or self.identity.get("depth_capable"):
            kind = "depth"
        return dict(name=name, driver=self.cfg.get("type", "uvc"),
                    position=name[:-7] if name.endswith("_camera") else name,
                    serial_number=self.identity.get("serial_number") or str(self.cfg.get("serial_number") or ""),
                    model=self.identity.get("model") or self.cfg.get("model") or "",
                    manufacturer=self.identity.get("manufacturer", ""),
                    imaging_type=self.cfg.get("imaging_type") or kind, depth_enabled=self.depth_enabled,
                    format=self.cfg.get("fourcc", "BGR8" if self.cfg.get("type") == "realsense" else "MJPG"),
                    binocular=bool(self.cfg.get("binocular")),
                    zmq=self.cfg.get("zmq_port") if self.cfg.get("enable_zmq") else None,
                    webrtc=self.cfg.get("webrtc_port") if self.cfg.get("enable_webrtc") else None,
                    codec=self.cfg.get("webrtc_codec") or "h264",
                    mode=mode_of(self.cfg), default=self.default, modes=self.modes,
                    measured=round(fps, 1), online=online, pending=self.pending, failed=self.failed)


class CameraConsole:
    def __init__(self, sensors, store, profile, token):
        self.store = store
        self.profile = profile
        self.token = token
        self.instance = secrets.token_hex(8)
        self.restarting = False
        self.lock = threading.Lock()
        self.channels = {
            name: Channel(cfg, store.defaults[name], name in store.rgbd_sources)
            for name, cfg in sensors.items() if name in store.defaults
        }

    def opened(self, name, camera):
        ch = self.channels[name]
        try:
            identity = identify(camera, ch.cfg)
        except Exception:
            log.warning("Cannot read device identity for %s", name, exc_info=True)
            identity = {}
        try:
            modes = camera_modes(camera, ch.cfg)
        except Exception:
            log.exception("Cannot enumerate %s modes", name)
            modes = []
        with self.lock:
            ch.identity = identity
            ch.modes = modes

    def publish(self, name, frame):
        with self.lock:
            ch = self.channels[name]
            ch.frame = frame
            ch.times.append(time.monotonic())

    def offline(self, name):
        with self.lock:
            ch = self.channels[name]
            ch.frame = None
            ch.times.clear()

    def commit(self, name, cfg):
        # The active config also backs the ZMQ config responder and RGB-D metadata.
        with self.lock:
            ch = self.channels[name]
            if self.restarting:
                raise RuntimeError("Restarting before mode was committed")
            self.store.save(name, mode_of(cfg))
            ch.cfg.update(image_shape=cfg["image_shape"], fps=cfg["fps"])
            ch.pending = None
            ch.failed = False

    def rollback(self, name):
        with self.lock:
            ch = self.channels[name]
            ch.pending = None
            ch.failed = True

    def app(self, stop):
        app = web.Application(client_max_size=1024)

        async def asset(request):
            file = request.path.lstrip("/") or "index.html"
            return web.FileResponse(STATIC / file, headers=HEADERS)

        def channel(request):
            name = request.match_info["name"]
            if name not in self.channels:
                raise web.HTTPNotFound()
            return self.channels[name]

        def authorize(request):
            if request.headers.get("Origin") != "https://" + request.host:
                raise web.HTTPForbidden()
            if not hmac.compare_digest(request.headers.get("Authorization", "").encode(),
                                       ("Bearer " + self.token).encode()):
                raise web.HTTPUnauthorized()

        async def status(request):
            with self.lock:
                data = [ch.describe(name) for name, ch in self.channels.items()]
            return web.json_response(dict(profile=self.profile, instance=self.instance,
                                          restarting=self.restarting, cameras=data), headers=HEADERS)

        async def preview(request):
            ch = channel(request)
            with self.lock:
                frame = ch.frame if ch.online() else None
            if frame is None:
                raise web.HTTPServiceUnavailable()
            # WebRTC-only sources have no JPEG. Only encode when a viewer asks.
            if not isinstance(frame, bytes):
                ok, data = await asyncio.get_running_loop().run_in_executor(None, cv2.imencode, ".jpg", frame)
                if not ok:
                    raise web.HTTPServiceUnavailable()
                frame = data.tobytes()
            return web.Response(body=frame, content_type="image/jpeg", headers=HEADERS)

        async def apply(request):
            authorize(request)
            ch = channel(request)
            try:
                mode = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            if not valid_mode(mode):
                raise web.HTTPBadRequest()
            mode = tuple(mode)
            with self.lock:
                if self.restarting or ch.pending:
                    raise web.HTTPConflict()
                if mode != ch.default and (not ch.online() or mode not in ch.modes):
                    raise web.HTTPBadRequest()
                if mode == mode_of(ch.cfg):
                    raise web.HTTPConflict()
                ch.failed = False
                ch.pending = mode
            return web.Response(status=202)

        async def restart(request):
            authorize(request)
            with self.lock:
                if self.restarting:
                    raise web.HTTPConflict()
                self.restarting = True
            asyncio.get_running_loop().call_later(0.4, stop)
            return web.Response(status=202)

        for url in ("/", "/console.css", "/console.js"):
            app.router.add_get(url, asset)
        app.router.add_get("/api/status", status)
        app.router.add_get("/api/{name}/frame", preview)
        app.router.add_post("/api/{name}/mode", apply)
        app.router.add_post("/api/restart", restart)
        return app

    async def run(self, server, host, port, tls):
        runner = web.AppRunner(self.app(server.stop), access_log=None, shutdown_timeout=2)
        try:
            await runner.setup()
            await web.TCPSite(runner, host, port, ssl_context=tls).start()
            while not server._stop_event.is_set():
                await asyncio.sleep(0.1)
        finally:
            await runner.cleanup()
