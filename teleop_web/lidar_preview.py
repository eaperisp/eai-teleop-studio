"""Read-only Livox preview over the existing ROS bridge. Never bind sensor ports."""
from __future__ import annotations

import asyncio
import base64
import math
import threading
import time

BRIDGE = "http://127.0.0.1:9090/"
CLOUD, IMU = "/livox/lidar", "/livox/imu"


def point_frame(msg, limit=4200):
    import numpy as np
    step, stride = int(msg["point_step"]), int(msg["row_step"])
    w, h = int(msg["width"]), int(msg["height"])
    if not 0 < w*h <= 2000000 or not 12 <= step <= 256 or stride < w*step:
        raise ValueError("无效的 PointCloud2 布局")
    fields = {f["name"]: f for f in msg["fields"]}
    names = ["x", "y", "z"] + (["intensity"] if "intensity" in fields else [])
    fmt = ">" if msg.get("is_bigendian") else "<"
    if any(fields[k]["datatype"] != 7 or fields[k]["count"] != 1 for k in names):
        raise ValueError("点云字段不是 float32")
    dtype = np.dtype(dict(names=names, formats=[fmt+"f4"]*len(names),
                          offsets=[fields[k]["offset"] for k in names], itemsize=step))
    data = base64.b64decode(msg["data"], validate=True)
    if len(data) != stride*h:
        raise ValueError("点云数据长度不符")
    a = np.ndarray((h,w), dtype=dtype, buffer=data, strides=(stride,step))
    xyz = np.stack([a[k] for k in names[:3]], axis=-1).reshape(-1,3)
    r = np.linalg.norm(xyz, axis=1)
    good = np.flatnonzero(np.isfinite(r) & (r > .001) & (r < 300))
    n = len(good)
    if not n:
        raise ValueError("本帧没有有效回波")
    ix = good[np.linspace(0,n-1,min(limit,n),dtype=np.int64)]
    intensity = np.nan_to_num(a["intensity"].ravel()[ix]).clip(0,255) if "intensity" in names else np.zeros(len(ix))
    points = np.column_stack((np.round(xyz[ix]*100), intensity)).astype(np.int32)
    hdr = msg["header"]
    stamp = hdr["stamp"]["secs"] + hdr["stamp"]["nsecs"]*1e-9
    return dict(frame=hdr["frame_id"], seq=hdr["seq"], stamp=stamp, count=w*h, valid=n,
                farthest=round(float(r[good].max()),2), points_cm=points.tolist())


class LidarPreview:
    def __init__(self, idle=12):
        self.lock = threading.Lock()
        self.idle = idle
        self.worker = None
        self.last_get = 0
        self.closed = False
        self.reset()

    def reset(self):
        self.frame, self.imu, self.error = {}, {}, ""
        self.last_cloud = self.last_imu = 0

    def snapshot(self):
        with self.lock:
            now = self.last_get = time.monotonic()
            if not self.closed and (not self.worker or not self.worker.is_alive()):
                self.reset()
                self.worker = threading.Thread(target=self._run, daemon=True, name="livox-preview")
                self.worker.start()
            return self._snapshot(now)

    def _snapshot(self, now):
        fresh = bool(self.frame and now-self.last_cloud < 1.8)
        imu = self.imu if now-self.last_imu < 1.8 else {}
        err = self.error or ("点云信号中断" if self.frame and not fresh else "")
        return dict(self.frame if fresh else {}, live=fresh, imu=imu, error=err,
                    topic=CLOUD, age_ms=round((now-self.last_cloud)*1000) if fresh else None)

    def close(self):
        with self.lock:
            self.closed = True
            worker = self.worker
        if worker:
            worker.join(timeout=2)

    def _wanted(self):
        with self.lock:
            return not self.closed and time.monotonic()-self.last_get < self.idle

    def _run(self):
        while self._wanted():
            try:
                asyncio.run(self._stream())
            except Exception as exc:
                with self.lock:
                    self.error = "未收到雷达数据，请检查 ROS bridge 9090 及 /livox/lidar。" + str(exc)[:110]
                    self.frame, self.imu = {}, {}
                time.sleep(.8)

    async def _stream(self):
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=2)) as session:
            async with session.ws_connect(BRIDGE, max_msg_size=12000000) as ws:
                for topic in (CLOUD, IMU):
                    await ws.send_json(dict(op="subscribe", topic=topic, throttle_rate=220, queue_length=1))
                start = time.monotonic()
                last = None
                while self._wanted():
                    if time.monotonic()-max(start,self.last_cloud) > 4:
                        raise TimeoutError("点云超时")
                    packet = await ws.receive_json(timeout=1.5)
                    if packet.get("op") != "publish":
                        continue
                    m = packet["msg"]
                    if packet["topic"] == CLOUD:
                        frame = point_frame(m)
                        seq, stamp = frame["seq"], frame["stamp"]
                        if last and last[1] == stamp:
                            continue
                        if last and seq > last[0] and stamp > last[1]:
                            frame["hz"] = round((seq-last[0])/(stamp-last[1]),1)
                        last = seq, stamp
                        with self.lock:
                            self.frame = frame
                            self.last_cloud, self.error = time.monotonic(), ""
                    elif packet["topic"] == IMU:
                        imu = {k:[round(float(m[k][c]),3) for c in "xyz"]
                               for k in ("linear_acceleration","angular_velocity")}
                        if all(math.isfinite(n) for a in imu.values() for n in a):
                            with self.lock:
                                self.imu, self.last_imu = imu, time.monotonic()
