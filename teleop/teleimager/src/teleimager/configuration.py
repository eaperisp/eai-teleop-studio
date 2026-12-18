"""Resolve camera profiles without opening devices, binding sockets or running modprobe."""
import os
from pathlib import Path

import yaml

PACKAGE = Path(__file__).resolve().parent
# H2 installations already generate/replace this file. Keep a single source of truth.
PROFILES = {
    "g1": PACKAGE / "profiles/g1.yaml",
    "g1d": PACKAGE / "profiles/g1d.yaml",
    "h2": PACKAGE.parent.parent / "cam_config_server.yaml",
}


def local_profile(key):
    return Path.home() / ".config" / "eai-teleimager" / "profiles" / f"{key}.yaml"


def resolve_config(profile=None, config=None):
    if profile is None and config is None:
        config = os.getenv("TELEIMAGER_CONFIG")
        profile = os.getenv("TELEIMAGER_PROFILE")
    if config:
        return Path(config).expanduser().resolve()
    key = (profile or "h2").lower().replace("-", "")
    if key not in PROFILES:
        raise ValueError(f"Unknown camera profile {profile!r}. Choose g1, g1d or h2.")
    local = local_profile(key)
    return local if local.is_file() else PROFILES[key]


def config_port():
    return int(os.getenv("TELEIMAGER_CONFIG_PORT", "60000"))


def validate_config(config):
    """Check the actual enabled transports, including legacy H2 inline depth."""
    if not isinstance(config, dict):
        raise ValueError("Expected a YAML mapping of camera topics")
    ports = {}

    def reserve(port, label):
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError(f"{label}: invalid TCP port {port!r}")
        if port in ports:
            raise ValueError(f"{label}: TCP port {port} already used by {ports[port]}")
        ports[port] = label

    def check_sensor(name, cfg):
        if cfg.get("imaging_type", "monocular") not in ("monocular", "binocular", "depth"):
            raise ValueError(f"{name}: invalid imaging_type")
        if "model" in cfg and not isinstance(cfg["model"], str):
            raise ValueError(f"{name}: model must be a string")
        shape = cfg.get("image_shape")
        if not isinstance(shape, (list, tuple)) or len(shape) != 2 or any(
            type(x) is not int or x <= 0 for x in shape
        ):
            raise ValueError(f"{name}: image_shape must be [height, width]")
        if cfg.get("type") == "realsense" and not cfg.get("serial_number"):
            raise ValueError(f"{name}: RealSense SDK serial_number is required")
        if cfg.get("type") == "opencv" and len(str(cfg.get("fourcc", "MJPG"))) != 4:
            raise ValueError(f"{name}: fourcc must contain four characters")
        if type(cfg.get("fps", 30)) is not int or cfg.get("fps", 30) <= 0:
            raise ValueError(f"{name}: fps must be a positive integer")

    reserve(config_port(), "config")
    video = config.get("webrtc", {})
    if not isinstance(video, dict) or not isinstance(video.get("bitrate", {}), dict):
        raise ValueError("webrtc and webrtc.bitrate must be mappings")
    rates = video.get("bitrate", {})
    values = [rates[k] for k in ("min", "default", "max") if k in rates]
    if any(type(v) is not int or v < 100000 for v in values) or values != sorted(values):
        raise ValueError("Expected 100000 <= min <= default <= max bitrate in bits/s")
    if type(video.get("gop_length", 60)) is not int or video.get("gop_length", 60) < 1:
        raise ValueError("webrtc.gop_length must be a positive integer")

    for name, cfg in config.items():
        if name == "webrtc":
            continue
        if not isinstance(cfg, dict):
            raise ValueError(f"{name}: expected a camera mapping")
        for key in ("enable_zmq", "enable_webrtc", "enable_depth", "direct_video_id"):
            if key in cfg and not isinstance(cfg[key], bool):
                raise ValueError(f"{name}.{key} must be true or false")
        if not (cfg.get("enable_zmq") or cfg.get("enable_webrtc")):
            continue
        kind = str(cfg.get("type", "uvc")).lower()
        if kind not in {"opencv", "opencv_depth", "uvc", "realsense", "isaacsim", "rgbd"}:
            raise ValueError(f"{name}: unsupported type {kind}")
        if cfg.get("enable_zmq"):
            reserve(cfg.get("zmq_port"), f"{name}.zmq")
        if kind == "rgbd":
            # Existing H2 YAML has enable_webrtc: true, webrtc_port: null for RGB-D.
            if not cfg.get("enable_zmq"):
                raise ValueError(f"{name}: RGB-D requires ZMQ")
            color = cfg.get("color_camera", "head_camera")
            if color not in config or config[color].get("type") in ("rgbd", "opencv_depth"):
                raise ValueError(f"{name}: invalid color_camera {color}")
            check_sensor(color, config[color])
            if isinstance(cfg.get("depth"), dict):
                check_sensor(f"{name}.depth", cfg["depth"])
            else:
                depth = cfg.get("depth_camera", "head_depth_camera")
                if depth == color and config[color].get("type") == "realsense":
                    if not config[color].get("enable_depth"):
                        raise ValueError(f"{color}: RGB-D requires enable_depth")
                elif depth not in config or config[depth].get("type") != "opencv_depth":
                    raise ValueError(f"{name}: invalid depth_camera {depth}")
                check_sensor(depth, config[depth])
            if type(cfg.get("fps", 30)) is not int or cfg.get("fps", 30) < 1:
                raise ValueError(f"{name}: invalid fps")
            continue
        check_sensor(name, cfg)
        if cfg.get("enable_webrtc") and kind != "opencv_depth":
            reserve(cfg.get("webrtc_port"), f"{name}.webrtc")
            if str(cfg.get("webrtc_codec") or "h264").lower() not in ("vp8", "h264"):
                raise ValueError(f"{name}: unsupported webrtc_codec")
    if len(ports) == 1:
        raise ValueError("No enabled streams")


def load_config(path):
    with open(path, encoding="utf-8") as stream:
        config = yaml.safe_load(stream)
    validate_config(config)
    return config
