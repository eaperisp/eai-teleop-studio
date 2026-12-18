"""Read-only H2 live view. Only Teleimager on this box can supply stream ports."""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

ROLES = {
    "head_camera": "头部",
    "torso_camera": "躯干",
    "left_wrist_camera": "左腕",
    "right_wrist_camera": "右腕",
}
LOOPBACK = "127.0.0.1"


class SceneUnavailable(RuntimeError):
    pass


def _config():
    import zmq

    port = int(os.environ.get("TELEIMAGER_CONFIG_PORT", "60000"))
    with zmq.Context.instance().socket(zmq.REQ) as request:
        request.linger = 0
        request.connect(f"tcp://{LOOPBACK}:{port}")
        request.send(b"GET_DATA")
        if not request.poll(1200, zmq.POLLIN):
            raise SceneUnavailable(f"盒子上的 Teleimager 配置服务未响应，请检查端口 {port}。")
        config = request.recv_json()
    if not isinstance(config, dict):
        raise SceneUnavailable("Teleimager 返回的相机配置无效。")
    return config


def _usb_models():
    """Read cached USB identity only. Never open a camera or probe capture modes."""
    models = {}
    for serial in Path("/sys/bus/usb/devices").glob("*/serial"):
        try:
            model = serial.with_name("product").read_text().strip()
            models[serial.read_text().strip()] = model
        except (OSError, UnicodeError):
            continue
    return models


def _port(cfg, key):
    port = cfg.get(key + "_port")
    if cfg.get("enable_" + key) and type(port) is int and 1024 <= port <= 65535:
        return port
    return None


def sources(config, models):
    depth = {c.get("color_camera", "head_camera") for c in config.values()
             if isinstance(c, dict) and c.get("type") == "rgbd" and c.get("enable_zmq")}
    for name, cfg in config.items():
        if not isinstance(cfg, dict) or not re.fullmatch(r"[\w-]{1,80}", name, re.ASCII):
            continue
        if cfg.get("type") in {"rgbd", "opencv_depth"} or cfg.get("data_format", "jpeg") != "jpeg":
            continue
        rtc, pub = _port(cfg, "webrtc"), _port(cfg, "zmq")
        if not (rtc or pub):
            continue
        serial = str(cfg.get("serial_number") or "")
        role = ROLES.get(name, name.removesuffix("_camera"))
        yield {
            "name": name, "label": role, "serial": serial if serial != "UNKNOWN" else "",
            "model": cfg.get("model") or models.get(serial),
            "imaging": cfg.get("imaging_type") or ("binocular" if cfg.get("binocular") else "monocular"),
            "depth": name in depth or bool(cfg.get("enable_depth")),
            "shape": cfg.get("image_shape"), "fps": cfg.get("fps"),
            "driver": cfg.get("type", "uvc"), "format": cfg.get("fourcc"),
            "codec": cfg.get("webrtc_codec"), "webrtc_port": rtc, "zmq_port": pub,
        }


@contextmanager
def subscriber(port):
    import zmq

    with zmq.Context.instance().socket(zmq.SUB) as sub:
        sub.linger = 0
        # JPEG topics are single-part. Never use CONFLATE on multipart RGB-D.
        sub.setsockopt(zmq.CONFLATE, 1)
        sub.setsockopt(zmq.SUBSCRIBE, b"")
        sub.connect(f"tcp://{LOOPBACK}:{port}")
        yield sub


def jpeg(sub, timeout_ms):
    if sub.poll(timeout_ms):
        data = sub.recv()
        if data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
            return data
    return None


def preview_jpeg(frame):
    """Limit the Wi-Fi cost of the HTTP fallback without changing the capture feed."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        # A minimal Web-only installation can still relay the original JPEG.
        return frame

    pixels = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
    if pixels is None or pixels.shape[1] <= 640:
        return frame
    h, w = pixels.shape[:2]
    small = cv2.resize(pixels, (640, max(1, round(h * 640 / w))), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 65])
    return encoded.tobytes() if ok else frame


class Scene:
    def __init__(self, scheme):
        self.scheme = scheme
        self._lock = threading.Lock()
        self._updated = 0
        self._inventory = None

    def _request(self, port, path, payload=None, agent=""):
        timeout = 32 if payload else 0.65
        if self.scheme == "https":
            # The box's own camera certificate may be self-signed. Destination is fixed.
            conn = http.client.HTTPSConnection(LOOPBACK, port, timeout=timeout,
                                               context=ssl._create_unverified_context())
        else:
            conn = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
        try:
            if payload is None:
                conn.request("GET", path)
            else:
                conn.request("POST", path, json.dumps(payload),
                             {"Content-Type": "application/json", "User-Agent": agent})
            response = conn.getresponse()
            if response.status != 200:
                raise SceneUnavailable(f"Teleimager 返回 HTTP {response.status}")
            body = json.loads(response.read(131072))
            if not isinstance(body, dict):
                raise SceneUnavailable("Teleimager 返回格式异常")
            return body
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise SceneUnavailable("无法连接盒子上的相机视频服务") from exc
        finally:
            conn.close()

    def _probe(self, camera):
        ready = False
        if camera["webrtc_port"]:
            try:
                ready = self._request(camera["webrtc_port"], "/healthz").get("ready") is True
            except SceneUnavailable:
                pass
        online = ready
        if not ready and camera["zmq_port"]:
            with subscriber(camera["zmq_port"]) as sub:
                online = jpeg(sub, 800) is not None
        return dict(camera, online=online, webrtc_ready=ready)

    def inventory(self, refresh=False):
        with self._lock:
            if not refresh and self._inventory is not None and time.monotonic() - self._updated < 5:
                return self._inventory
            self._inventory = None
            try:
                cameras = list(sources(_config(), _usb_models()))
                with ThreadPoolExecutor(max_workers=4) as pool:
                    self._inventory = list(pool.map(self._probe, cameras))
            except (ImportError, ValueError, OSError) as exc:
                raise SceneUnavailable("相机配置读取失败，请检查盒子上的 Teleimager 和 pyzmq。") from exc
            self._updated = time.monotonic()
            return self._inventory

    def stream_port(self, name, protocol):
        for item in self.inventory():
            if item["name"] == name and item[protocol + "_port"]:
                return item[protocol + "_port"]
        raise SceneUnavailable("该相机没有启用对应的视频输出。")

    def offer(self, name, payload, agent):
        sdp, codec = payload.get("sdp"), payload.get("codec", "h264")
        if payload.get("type") != "offer" or not isinstance(sdp, str) or not sdp.startswith("v=0"):
            raise ValueError("无效的 WebRTC 请求")
        if codec not in ("h264", "vp8"):
            raise ValueError("不支持的视频编码")
        port = self.stream_port(name, "webrtc")
        preview = "grid" if payload.get("preview") == "grid" else "single"
        answer = self._request(port, "/offer", {
            "type": "offer", "sdp": sdp, "codec": codec, "preview": preview,
        }, agent)
        if answer.get("type") != "answer" or not isinstance(answer.get("sdp"), str):
            raise SceneUnavailable("未收到有效的视频协商响应")
        return {"type": "answer", "sdp": answer["sdp"]}

    def mjpeg(self, name, handler):
        port = self.stream_port(name, "zmq")
        with subscriber(port) as sub:
            frame = jpeg(sub, 2000)
            if not frame:
                raise SceneUnavailable("未收到相机彩色帧")
            handler.close_connection = True
            try:
                handler.connection.settimeout(3)
                # Bound the TCP queue too, otherwise old frames accumulate after CONFLATE.
                handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
                handler.send_response(200)
                handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("X-Accel-Buffering", "no")
                handler.send_header("Connection", "close")
                handler.end_headers()
                while frame:
                    started = time.monotonic()
                    frame = preview_jpeg(frame)
                    handler.wfile.write(
                        f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode()
                        + frame + b"\r\n"
                    )
                    # Wait before reading so the subscriber always supplies the latest frame.
                    time.sleep(max(0, 1 / 12 - (time.monotonic() - started)))
                    frame = jpeg(sub, 3000)
            except OSError:
                # Switching views, a slow viewer or closing a tab ends just this subscription.
                return
