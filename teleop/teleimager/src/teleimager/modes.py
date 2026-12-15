"""Discover capture modes on the already opened sensor. Persist only verified changes."""
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile

import cv2

from .configuration import validate_config

STATE_DIR = Path.home() / ".config" / "eai-teleimager"
log = logging.getLogger(__name__)


def mode_of(cfg):
    height, width = cfg["image_shape"]
    return width, height, cfg.get("fps", 30)


def mode_settings(mode):
    width, height, fps = mode
    return {"image_shape": [height, width], "fps": fps}


def valid_mode(mode):
    return (isinstance(mode, (tuple, list)) and len(mode) == 3
            and all(type(n) is int and n > 0 for n in mode)
            and mode[0] <= 8192 and mode[1] <= 4320 and mode[2] <= 120)


class ModeStore:
    """The YAML fingerprint isolates different profiles, serial numbers and edits."""

    def __init__(self, config, directory=STATE_DIR):
        digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
        self.path = directory / f"modes-{digest}.json"
        # An RGB-D output may be the only subscriber of its physical color source.
        self.rgbd_sources = {
            cfg.get("color_camera", "head_camera") for cfg in config.values()
            if cfg.get("type", "").lower() == "rgbd" and cfg.get("enable_zmq")
        }
        self.defaults = {
            name: mode_of(cfg) for name, cfg in config.items()
            if name != "webrtc" and cfg.get("type", "uvc").lower() in ("uvc", "realsense", "opencv")
            and (cfg.get("enable_zmq") or cfg.get("enable_webrtc") or name in self.rgbd_sources)
        }
        self.saved = {}

    def restore(self, config):
        try:
            saved = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(saved, dict) or any(
                    k not in self.defaults or not valid_mode(v) for k, v in saved.items()):
                raise ValueError("invalid camera modes")
            changed = {k: dict(config[k], **mode_settings(v)) for k, v in saved.items()}
            validate_config({**config, **changed})
            config.update(changed)
            self.saved = saved
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("Ignoring invalid mode file %s: %s", self.path, exc)

    def save(self, name, mode):
        saved = dict(self.saved)
        if mode == self.defaults[name]:
            saved.pop(name, None)
        else:
            saved[name] = mode
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as tmp:
            try:
                json.dump(saved, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        self.saved = saved


# Linux videodev2.h: VIDIOC_ENUM_FRAMESIZES, VIDIOC_ENUM_FRAMEINTERVALS.
# Enumerate discrete modes of the selected pixel format without touching streaming.
def v4l2_modes(path, fourcc):
    import fcntl
    import struct
    with open(path, "rb", buffering=0) as stream:
        fmt = int.from_bytes(fourcc.encode("ascii"), "little")
        for index in range(128):
            size = bytearray(44)
            struct.pack_into("II", size, 0, index, fmt)
            try:
                fcntl.ioctl(stream, 0xc02c564a, size)
            except OSError:
                break
            kind, w, h = struct.unpack_from("III", size, 8)
            if kind != 1:
                continue
            for i in range(128):
                interval = bytearray(52)
                struct.pack_into("IIII", interval, 0, i, fmt, w, h)
                try:
                    fcntl.ioctl(stream, 0xc034564b, interval)
                except OSError:
                    break
                kind, num, den = struct.unpack_from("III", interval, 16)
                if kind == 1 and num:
                    yield w, h, round(den / num)


def realsense_modes(device, depth=False):
    import pyrealsense2 as rs
    profiles = [p for sensor in device.query_sensors() for p in sensor.get_stream_profiles()]

    def available(stream, fmt):
        return {(p.as_video_stream_profile().width(), p.as_video_stream_profile().height(), p.fps())
                for p in profiles if p.stream_type() == stream and p.format() == fmt}

    color = available(rs.stream.color, rs.format.bgr8)
    return color & available(rs.stream.depth, rs.format.z16) if depth else color


def camera_modes(camera, cfg):
    kind = cfg.get("type", "uvc").lower()
    if kind == "opencv":
        modes = v4l2_modes(camera._video_path, camera._fourcc)
    elif kind == "uvc":
        modes = ((m.width, m.height, m.fps) for m in camera.cap.available_modes
                 if m.format_name == "MJPG")
    elif kind == "realsense":
        modes = realsense_modes(camera._device, cfg.get("enable_depth"))
    else:
        return []
    return sorted({m for m in modes if valid_mode(m)})


def verify_frame(camera, cfg):
    """Reject driver substitutions before publishing or saving the requested mode."""
    width, height, fps = mode_of(cfg)
    if cfg.get("type") == "opencv":
        actual = camera.cap.get(cv2.CAP_PROP_FPS)
        if abs(actual - fps) > 0.5:
            raise ValueError(f"Driver reported {actual} FPS, requested {fps}")
    frame = camera.get_bgr_frame()
    if frame is None:
        import numpy as np
        frame = cv2.imdecode(np.frombuffer(camera.get_jpeg_bytes(), np.uint8), cv2.IMREAD_COLOR)
    if frame is None or frame.shape[:2] != (height, width):
        raise ValueError(f"Expected {width} x {height} image")
