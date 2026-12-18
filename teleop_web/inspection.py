"""Lifecycle of the H2 inspection devices. No I/O at import or console startup."""
from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import threading
import time

from teleop_web.k8t import K8T, number

DEFAULT_SDK = "~/.local/share/eai-teleop-studio/des-119"
DEFAULT_BAND = {"low": 20, "high": 50, "mains": 50, "range": 6}


def acoustic_settings(payload):
    data = {**DEFAULT_BAND, **payload}
    low = number(data, "low", 2, 100)
    high = number(data, "high", 2, 100)
    mains = number(data, "mains", 50, 60)
    if low >= high or mains not in (50, 60):
        raise ValueError("下限必须小于上限，工频仅支持 50 或 60 Hz")
    return dict(low=low, high=high, mains=mains, range=number(data, "range", 3, 12))


def sdk_environment(root):
    target = platform.machine() + "-linux-gnu"
    lib = root / "libmicArrSDK" / target
    deps = root / "libmicArrSDK_dependency" / target
    if not (lib / "libmicArrSDK.so").is_file() or not deps.is_dir():
        raise ValueError(f"未找到 {target} 的声纹 SDK，请设置 DES_SDK_ROOT")
    if not (root / "micArrSDKDemo" / "pdmodel").is_file():
        raise ValueError("缺少局放模型 micArrSDKDemo/pdmodel")
    # Only the isolated worker may see the manufacturer's FFmpeg libraries.
    return dict(os.environ, DES_SDK_ROOT=str(root), LD_LIBRARY_PATH=f"{lib}:{deps}",
                OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")


def usb_hubs(root=Path("/sys/bus/usb/devices")):
    """Show actual downstream port status even before the SDK can open a device."""
    def read(path):
        try:
            return path.read_text().strip()
        except OSError:
            return ""
    hubs = []
    for d in sorted(root.glob("[0-9]*-*")):
        if ":" in d.name or read(d / "bDeviceClass") != "09":
            continue
        ports = []
        for port in sorted(d.glob("*:*/"+d.name+"-port*")):
            index = port.name.rsplit("port", 1)[-1]
            child = root / (d.name+"."+index)
            ports.append(dict(port=index, state=read(port/"state"),
                              product=read(child/"product"), vid=read(child/"idVendor"),
                              pid=read(child/"idProduct"), overcurrent=read(port/"over_current_count")))
        hubs.append(dict(path=d.name, model=read(d/"product"), ports=ports))
    return hubs


def mjpeg_frames(stream):
    buf = bytearray()
    while chunk := stream.read1(65536):
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                del buf[:-1]
                break
            end = buf.find(b"\xff\xd9", start + 2)
            if end < 0:
                if len(buf) > 4_000_000:
                    raise ValueError("云台视频帧过大")
                break
            yield {"jpeg": base64.b64encode(buf[start:end+2]).decode("ascii"), "captured": time.time()}
            del buf[:end+2]


class Inspection:
    """One producer per device, shared latest frame, automatic idle release."""

    def __init__(self, idle=45):
        self.sdk = Path(os.getenv("DES_SDK_ROOT", DEFAULT_SDK)).expanduser().resolve()
        self.host = os.getenv("HEQ_K8T_IP", "192.168.144.64")
        self.gimbal = K8T(self.host)
        self.idle = idle
        self.lock = threading.RLock()
        self.processes = {}
        self.last_read = {}
        self.since = {}
        self.frames = {}
        self.errors = {}
        self.settings = DEFAULT_BAND
        self.closed = False

    def _spawn(self, key, options):
        if key == "acoustic":
            settings = acoustic_settings(options)
            env = sdk_environment(self.sdk)
            cmd = [sys.executable, str(Path(__file__).with_name("des_worker.py")), json.dumps(settings)]
            self.settings = settings
        else:
            ipaddress.IPv4Address(self.host)
            env = None
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-rtsp_transport", "tcp",
                   "-i", f"rtsp://{self.host}:558/live/single", "-an", "-vf", "fps=6,scale=800:-2",
                   "-threads", "1", "-q:v", "5", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
            self.gimbal.start()
        try:
            proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            if key == "gimbal":
                self.gimbal.close()
            raise
        self.frames.pop(key, None)
        self.errors.pop(key, None)
        self.processes[key] = proc
        self.since[key] = self.last_read[key] = time.monotonic()
        threading.Thread(target=self._read, args=(key, proc), daemon=True).start()
        threading.Thread(target=self._monitor, args=(key, proc), daemon=True).start()

    def _read(self, key, proc):
        reason = "声纹进程退出，请检查 SDK 依赖及 USB 连接" if key == "acoustic" else "RTSP 无视频，请检查网线、地址与推流设置"
        try:
            with proc.stdout as stream:
                records = map(json.loads, stream) if key == "acoustic" else mjpeg_frames(stream)
                for data in records:
                    with self.lock:
                        if self.processes.get(key) is not proc:
                            return
                        if data.get("error"):
                            reason = data["error"]
                            break
                        self.frames[key] = (time.monotonic(), data)
                        self.errors.pop(key, None)
        except (OSError, ValueError) as exc:
            reason = f"预览解析出错：{exc}"
        finally:
            with self.lock:
                if self.processes.get(key) is proc:
                    self.errors[key] = reason
                    if key == "acoustic":
                        self._stop(key, keep_error=True)
                    # Keep UDP telemetry available even if RTSP fails.

    def _monitor(self, key, proc):
        while True:
            time.sleep(.5)
            with self.lock:
                if self.processes.get(key) is not proc:
                    return
                now = time.monotonic()
                if now - self.last_read[key] > self.idle:
                    self._stop(key)
                    return
                stamp, _ = self.frames.get(key, (self.since[key], None))
                if now - stamp > 10:
                    if key == "gimbal" and self.gimbal.snapshot()["ready"]:
                        self.errors[key] = "视频超时，UDP 仍在线。请断开后重连视频。"
                        continue
                    self.errors[key] = ("未收到声纹数据，请检查 USB 与 SDK" if key == "acoustic"
                                        else "未收到云台数据，请检查供电、网口和同网段配置")
                    self._stop(key, keep_error=True)
                    return

    def _stop(self, key, keep_error=False):
        if key == "gimbal":
            self.gimbal.close()
        proc = self.processes.pop(key, None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        if not keep_error:
            self.errors.pop(key, None)
            self.frames.pop(key, None)

    def request(self, key, payload=None):
        with self.lock:
            if self.closed or key not in ("acoustic", "gimbal"):
                raise ValueError("设备不可用")
            if payload is not None:
                action = payload.get("action")
                if action == "stop":
                    self._stop(key)
                elif action == "start":
                    if key in self.processes:
                        raise ValueError("设备正在使用，请先停止再调整参数")
                    self._spawn(key, payload)
                elif key == "gimbal":
                    self.gimbal.execute(payload)
                else:
                    raise ValueError("未知声纹指令")
            now = self.last_read[key] = time.monotonic()
            stamp, frame = self.frames.get(key, (0, {}))
            running = key in self.processes
            fresh = running and now - stamp < 2
            data = dict(frame) if fresh else {k: frame[k] for k in ("sdk", "devices", "channels", "firmware", "module") if k in frame}
            if key == "gimbal":
                data.update(self.gimbal.snapshot())
            else:
                data.update(settings=self.settings, hubs=usb_hubs(), installed=(self.sdk / "libmicArrSDK").is_dir())
            data.update(running=running, live=fresh and ("frame" in data or "jpeg" in data),
                        error=self.errors.get(key, ""))
            return data

    def close(self):
        with self.lock:
            self.closed = True
            for key in tuple(self.processes):
                self._stop(key)
