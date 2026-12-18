"""HEQ K8T-V3, shared protocol v1.4.56 (pages 4–11, 20–32, 73–74)."""
from __future__ import annotations

import math
import socket
import struct
import threading
import time

GIMBAL, CAMERA = 3, 4
MODES = {"thermal": 0, "visible": 5, "split": 7}


def crc(data: bytes) -> int:
    value = 0xffff
    for byte in data:
        last = (value & 255) ^ byte
        last ^= (last << 4) & 255
        value = (value >> 8) ^ (last << 8) ^ (last << 3) ^ (last >> 4)
    return value


def encode(system, message, payload, seq, source=1):
    body = bytes([len(payload), system, 1, seq, source, 1]) + message.to_bytes(3, "little") + payload
    return b"\xfd" + body + struct.pack("<H", crc(body))


def packets(data):
    """Accept whole, CRC-verified HEQ frames addressed to this app or broadcast."""
    pos = 0
    while pos + 12 <= len(data):
        pos = data.find(b"\xfd", pos)
        if pos < 0 or pos + 12 > len(data):
            break
        end = pos + 12 + data[pos + 1]
        if end > len(data) or crc(data[pos+1:end-2]) != int.from_bytes(data[end-2:end], "little"):
            pos += 1
            continue
        if data[pos+2] in (0, 1) and data[pos+3] in (0, 1):
            yield data[pos+5], int.from_bytes(data[pos+7:pos+10], "little"), data[pos+10:end-2]
        pos = end


def number(data, key, low, high, *, integer=False):
    value = data.get(key)
    if (type(value) not in (int, float) or not low <= value <= high or
            not math.isfinite(value) or (integer and int(value) != value)):
        raise ValueError(f"{key} 应为 {low} 到 {high} 之间的{'整数' if integer else '数值'}")
    return int(value) if integer else value


def command(data):
    action = data.get("action")
    if action == "mode":
        mode = data.get("mode")
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("请选择可见光、红外或分屏")
        return CAMERA, 0x318, bytes([MODES[mode], 0])
    if action == "aim":
        pitch = number(data, "pitch", -90, 30)
        yaw = number(data, "yaw", -120, 120)
        return GIMBAL, 0x12, struct.pack("<BHBHB", pitch < 0, round(abs(pitch)*100),
                                         yaw > 0, round(abs(yaw)*100), 0)
    if action == "measure":
        if type(data.get("enable")) is not bool:
            raise ValueError("需要指定测温开关")
        return CAMERA, 0x108, bytes([0 if data["enable"] else 1, 0])
    if action == "gain":
        return CAMERA, 0x123, bytes([number(data, "gain", 0, 2, integer=True), 0])
    if action in ("point", "area"):
        x = number(data, "x", 320, 1599, integer=True)
        y = number(data, "y", 28, 1051, integer=True)
        if action == "point":
            return CAMERA, 0x10f, struct.pack("<HHB", x, y, 0)
        w = number(data, "width", 1, 1280, integer=True)
        h = number(data, "height", 1, 1024, integer=True)
        if x-w/2 < 320 or x+w/2 > 1599 or y-h/2 < 28 or y+h/2 > 1051:
            raise ValueError("测温矩形超出红外有效区，请调整中心或尺寸")
        return CAMERA, 0x110, struct.pack("<HHHHB", w, h, x, y, 0)
    raise ValueError("未知云台指令")


def telemetry(system, msg, p):
    # K8T-V3 firmware 1.0.111 forwards both units' periodic data through
    # system 4 with the report prefix 0x02. ACKs (0x01) remain distinct.
    if system in (GIMBAL, CAMERA) and 0x020001 <= msg <= 0x020004:
        msg &= 0xffff
        system = GIMBAL if msg in (1, 2) else CAMERA
    if system == GIMBAL:
        if msg == 1 and len(p) >= 7:
            return {"model": p[1], "link": p[0], "self_test": p[2]}
        if msg == 2 and len(p) >= 20:
            yaw, roll, pitch = struct.unpack_from("<3h", p)
            return {"yaw": yaw/100, "roll": roll/100, "pitch": pitch/100}
    elif system == CAMERA:
        if msg == 3 and len(p) >= 16:
            return {"mode_id": p[3], "mode": {0: "thermal", 5: "visible", 6: "visible", 7: "split"}.get(p[3], "unknown")}
        if msg == 4 and len(p) >= 34:
            maximum, minimum, center, point, mean = struct.unpack_from("<5h", p)
            return {"temperature": dict(maximum=maximum/10, minimum=minimum/10, center=center/10,
                                         point=point/10, mean=mean/10,
                                         hotspot=struct.unpack_from("<HH", p, 10),
                                         xy=struct.unpack_from("<HH", p, 22))}
        if msg == 0x010317 and len(p) >= 5 and p[:2] == b"\0\0":
            return {"version": ".".join(map(str, p[2:5]))}
        if msg == 0x010100 and len(p) >= 23 and p[:2] == b"\0\0":
            return {"radiometric": bool(p[3] & 4), "enabled": not p[3] & 1,
                    "kind": "area" if p[3] & 2 else "point", "gain": p[5]}
    return {}


class K8T:
    """Single UDP owner. A fresh V3 heartbeat is required for every write."""

    def __init__(self, host, port=1030):
        self.endpoint = (host, port)
        self.lock = threading.RLock()
        self.sock = None
        self.seq = 0
        self.state = {}
        self.updated = {}
        self.pending = None
        self.gimbal_target = GIMBAL
        self.aim = None

    def start(self):
        with self.lock:
            if self.sock:
                return
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.connect(self.endpoint)
                sock.settimeout(.3)
            except OSError:
                sock.close()
                raise
            self.sock = sock
            self.updated, self.state, self.pending = {}, {}, None
            self.gimbal_target, self.aim = GIMBAL, None
            threading.Thread(target=self._listen, args=(sock,), daemon=True).start()

    def _send(self, target, msg, body):
        self.seq = (self.seq + 1) % 256
        self.sock.send(encode(target, msg, body, self.seq))

    def _listen(self, sock):
        probe = 0
        while True:
            with self.lock:
                if sock is not self.sock:
                    return
                now = time.monotonic()
                if now >= probe:
                    probe = now + 3
                    try:
                        for mid in (0x317, 0x100):
                            self._send(CAMERA, mid, b"\x01\x00")
                    except OSError:
                        pass
            try:
                raw = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(.15)
                continue
            with self.lock:
                if sock is not self.sock:
                    return
                for src, msg, data in packets(raw):
                    self._receive(src, msg, data)

    def _receive(self, src, msg, data):
        now = time.monotonic()
        if self.pending and (src, msg) == self.pending[:2] and len(data) >= 2:
            code = int.from_bytes(data[:2], "little")
            self.pending = None
            self.state["ack"] = f"设备拒绝指令 0x{code:04X}" if code else "设备已应答"
            if msg == 0x10012 and self.aim and (code or self.aim["status"] != "reached"):
                self.aim["status"] = "rejected" if code else "accepted"
            if not code and msg in (0x10108, 0x1010f, 0x10110, 0x10123):
                self.state.pop("temperature", None)
                self.updated.pop("radiometric", None)
                try:
                    self._send(CAMERA, 0x100, b"\x01\x00")
                except OSError:
                    pass
        info = telemetry(src, msg, data)
        if "model" in info:
            # V3 forwards the gimbal through the payload controller (sysid 4).
            # Direct controllers still report and accept commands on sysid 3.
            self.gimbal_target = src
        if "pitch" in info and self.aim and self.aim["status"] in ("sent", "accepted"):
            within = all(abs(info[k] - self.aim[k]) <= .5 for k in ("pitch", "yaw"))
            self.aim["samples"] = self.aim["samples"] + 1 if within else 0
            if self.aim["samples"] >= 3:
                self.aim["status"] = "reached"
        self.state.update(info)
        self.updated.update(dict.fromkeys(info, now))

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            if self.pending and now - self.pending[2] > 2:
                self.pending = None
                self.state["ack"] = "指令应答超时，请检查实际状态"
            if self.aim and self.aim["status"] in ("sent", "accepted") and now - self.aim["started"] > 8:
                self.aim["status"] = "timeout"
            data = {k: v for k, v in self.state.items()
                    if k == "ack" or now - self.updated.get(k, -100) <
                    (7 if k in {"version", "radiometric", "enabled", "kind", "gain"} else 2)}
            ready = data.get("model") == 6 and data.get("link") == 0
            if self.aim:
                data["aim"] = {k: self.aim[k] for k in ("pitch", "yaw", "status")}
            if "self_test" in data:
                data["infrared_ok"] = bool(data["self_test"] & 1)
            if not (ready and data.get("infrared_ok") and data.get("radiometric") and data.get("enabled")):
                data.pop("temperature", None)
            return dict(data, ready=ready, pending=bool(self.pending), host=self.endpoint[0])

    def synchronize_clock(self, offset_minutes):
        # Deliberately not reachable from the HTTP command parser.
        with self.lock:
            data = self.snapshot()
            if not self.sock or not data["ready"] or data["pending"]:
                raise ValueError("云台未就绪或已有操作")
            if not -720 <= offset_minutes <= 840:
                raise ValueError("时区范围不正确")
            body = struct.pack("<Qii", time.time_ns() // 1_000_000, offset_minutes, 0)
            self._send(CAMERA, 0x30e, body)
            self.pending = (CAMERA, 0x1030e, time.monotonic())
            self.state["ack"] = "等待授时应答"

    def execute(self, payload):
        target, msg, body = command(payload)
        with self.lock:
            data = self.snapshot()
            if not self.sock or not data["ready"]:
                raise ValueError("尚未收到 K8T-V3 的正常状态帧")
            if data["pending"]:
                raise ValueError("上一条指令仍在等待应答")
            if msg in (0x108, 0x123, 0x10f, 0x110) and not data.get("radiometric"):
                raise ValueError("未确认测温版机芯")
            if (msg in (0x123, 0x10f, 0x110) or (msg == 0x108 and payload.get("enable"))) and not data.get("infrared_ok"):
                raise ValueError("红外机芯自检未通过")
            if msg in (0x10f, 0x110) and not data.get("enabled"):
                raise ValueError("请先开启测温")
            if target == GIMBAL:
                target = self.gimbal_target
            self._send(target, msg, body)
            if msg == 0x12:
                self.aim = dict(pitch=payload["pitch"], yaw=payload["yaw"], status="sent",
                                samples=0, started=time.monotonic())
            else:
                self.aim = None
            self.pending = (target, 0x10000 | msg, time.monotonic())
            self.state["ack"] = f"已发送 0x{msg:06X}，等待应答"

    def close(self):
        with self.lock:
            if self.sock:
                self.sock.close()
            self.sock, self.pending, self.state, self.updated = None, None, {}, {}
            self.gimbal_target, self.aim = GIMBAL, None
