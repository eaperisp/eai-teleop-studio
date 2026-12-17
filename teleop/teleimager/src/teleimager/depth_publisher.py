"""Teleimager hook for a single head-camera pipeline. No second sensor owner."""

import json
import logging
import threading
import time
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

import numpy as np
import zmq

from .rgbd_sync import timing

LOG = logging.getLogger(__name__)
CONFIG = Path.home() / ".config/eai-teleimager/unitask-rgbd.json"


def intrinsics(profile):
    k = profile.as_video_stream_profile().get_intrinsics()
    if any(abs(c) > 1e-6 for c in k.coeffs):
        raise ValueError("This publisher needs rectified pinhole profiles")
    return [k.width, k.height, k.fx, k.fy, k.ppx, k.ppy]


def configure(rs, config, name, serial, fps):
    if name != "head_camera" or not CONFIG.is_file():
        return None
    options = json.loads(CONFIG.read_text(encoding="utf8"))
    if serial != options["serial"] or fps != 30:
        LOG.warning("RGB-D unavailable: expected the configured head camera at 30 FPS")
        return None
    config.enable_stream(rs.stream.depth, 848, 480, rs.format.z16, 30)
    return PairPublisher(rs, **options)


@dataclass(frozen=True)
class Exposure:
    sequence: int
    us: int
    stamp: float
    domain: object
    data: bytes
    timestamp_ms: float = 0.


class PairPublisher:
    """Keep depth and its own JPEG together even when the encoder skips frames."""

    def __init__(self, rs, bind, port, box, serial):
        self.rs = rs
        self.bind = IPv4Address(bind)
        self.box = IPv4Address(box)
        self.port = int(port)
        if self.bind.is_unspecified or self.box.is_unspecified or not 1 <= self.port <= 65535:
            raise ValueError("Specify wired addresses and port")
        self.serial = serial
        self.used = (-1, -1)
        self.pending = None
        self.packet = None
        self.condition = threading.Condition()
        self.closed = False
        self.thread = None
        self.dropped = 0
        self.accepted = 0

    def start(self, profile):
        rs = self.rs
        device = profile.get_device()
        if device.get_info(rs.camera_info.serial_number) != self.serial:
            raise ValueError("Head camera identity changed")
        depth = profile.get_stream(rs.stream.depth)
        color = profile.get_stream(rs.stream.color)
        k = intrinsics(color)
        ext = depth.get_extrinsics_to(color)
        rgb = dict(k=k, rotation=ext.rotation, translation=ext.translation)
        self.meta = dict(version=2, serial=self.serial, depth=intrinsics(depth), stride=1,
                         scale=device.first_depth_sensor().get_depth_scale(),
                         colors={f"{k[0]}x{k[1]}": rgb})
        self.thread = threading.Thread(target=self.serve, daemon=True, name="unitask-rgbd")
        self.thread.start()

    def reject(self, reason):
        with self.condition:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 300 == 0:
                LOG.warning("RGB-D rejected %d frame pairs: %s", self.dropped, reason)

    def sample(self, frames, color):
        """Copy timestamps and depth before the SDK reuses its buffers."""
        stamp = time.monotonic()
        key = self.rs.frame_metadata_value.sensor_timestamp
        try:
            depth = frames.get_depth_frame()
            if not color or not depth or not all(f.supports_frame_metadata(key) for f in (depth, color)):
                raise ValueError("missing exposure timestamp")
            domain = depth.get_frame_timestamp_domain()
            if domain != color.get_frame_timestamp_domain() or domain not in (
                    self.rs.timestamp_domain.hardware_clock, self.rs.timestamp_domain.global_time):
                raise ValueError("unverified timestamp domains")
            color_info = (color.get_frame_number(), color.get_frame_metadata(key), domain)
            z16 = np.asanyarray(depth.get_data()).astype("<u2", copy=False).tobytes()
            sample = Exposure(depth.get_frame_number(), depth.get_frame_metadata(key), stamp,
                              domain, z16, depth.get_timestamp())
            return self, stamp, color_info, sample
        except (ValueError, RuntimeError) as exc:
            self.reject(exc)
            return None

    def publish(self, stamp, color_info, depth, jpeg):
        """Pair only complete captures from this pipeline, after JPEG encoding."""
        if self.closed or not jpeg:
            return
        sequence, us, domain = color_info
        color = Exposure(sequence, us, stamp, domain, jpeg)
        # Near a phase crossing SDK framesets may be off by one exposure.
        # Search only this and the adjacent acquisition, never a separate JPEG feed.
        candidates = [(depth, color)]
        if self.pending:
            last_depth, last_color = self.pending
            if 0 <= stamp - last_depth.stamp <= 2 / 30:
                candidates.extend(((last_depth, color), (depth, last_color)))
        self.pending = (depth, color)
        best = None
        for d, c in candidates:
            if d.domain != c.domain or d.sequence <= self.used[0] or c.sequence <= self.used[1]:
                continue
            try:
                sync = timing(d.us, c.us, c.sequence)
            except ValueError:
                continue
            if best is None or sync["skew_us"] < best[0]["skew_us"]:
                best = sync, d, c
        if best is None:
            self.reject("no unused exposures within half a frame")
            return
        sync, d, c = best
        with self.condition:
            if self.closed:
                return
            self.used = d.sequence, c.sequence
            self.accepted += 1
            meta = dict(self.meta, timestamp_ms=d.timestamp_ms, sequence=d.sequence, sync=sync,
                        accepted=self.accepted, dropped=self.dropped)
            header = json.dumps(meta, allow_nan=False).encode()
            self.packet = (min(d.stamp, c.stamp), [header, d.data, c.data])
            self.condition.notify_all()

    def next_pair(self):
        # Wait for a new acquisition, never return a stale image on a camera stall.
        requested = time.monotonic()
        with self.condition:
            ready = self.condition.wait_for(
                lambda: self.closed or (self.packet and self.packet[0] > requested), .65)
            if not ready or self.closed or time.monotonic() - self.packet[0] > .2:
                return [b"unavailable"]
            return self.packet[1]

    def serve(self):
        with zmq.Context() as context, context.socket(zmq.REP) as socket:
            socket.linger = 0
            socket.setsockopt(zmq.TCP_ACCEPT_FILTER, f"{self.box}/32".encode())
            socket.setsockopt(zmq.MAXMSGSIZE, 256)
            socket.bind(f"tcp://{self.bind}:{self.port}")
            while not self.closed:
                if socket.poll(150):
                    request = socket.recv_multipart()
                    socket.send_multipart(self.next_pair() if request == [b"rgbd-v1"] else [b"unsupported"])

    def close(self):
        with self.condition:
            self.closed = True
            self.packet = None
            self.condition.notify_all()
        if self.thread:
            self.thread.join(timeout=1)
