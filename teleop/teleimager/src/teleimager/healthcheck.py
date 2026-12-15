"""Check the live configuration, frame freshness and ZMQ payloads without storing images."""
import argparse
from contextlib import ExitStack
import json
import os
import ssl
import time
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

import zmq
import cv2
import numpy as np

from .modes import ModeStore
from .configuration import config_port, load_config, resolve_config


def _jpeg_matches(data, shape):
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return False
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    return image is not None and image.shape[:2] == tuple(shape)


def check_message(cfg, parts):
    kind = cfg.get("data_format", "jpeg")
    if kind == "rgbd":
        if len(parts) != 3:
            return False
        info = json.loads(parts[0])
        h, w = info["depth_shape"]
        return (info["data_format"] == "rgbd" and len(parts[2]) == h * w * 2
                and _jpeg_matches(parts[1], info["color_shape"]))
    if len(parts) != 1:
        return False
    if kind == "depth_z16":
        h, w = cfg["image_shape"]
        return len(parts[0]) == h * w * 2
    return _jpeg_matches(parts[0], cfg["image_shape"])


def check(config, timeout, require_all=True):
    # Trust is checked separately by deployment. This probe is loopback-only,
    # including on robots using a self-signed WebRTC certificate.
    scheme = os.getenv("XR_TELEOP_WEBRTC_SCHEME", "https")
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl._create_unverified_context()))
    end = time.monotonic() + timeout
    with zmq.Context() as context, ExitStack() as stack:
        req = stack.enter_context(context.socket(zmq.REQ))
        req.linger = 0
        req.connect(f"tcp://127.0.0.1:{config_port()}")
        req.send(b"GET_DATA")
        if not req.poll(int(timeout * 1000)):
            raise RuntimeError("Configuration service did not respond")
        live = req.recv_json()
        sockets = {}
        pending = set()
        for name, cfg in config.items():
            if name == "webrtc":
                continue
            for key in ("type", "serial_number", "image_shape", "fps", "zmq_port", "webrtc_port"):
                if live.get(name, {}).get(key) != cfg.get(key):
                    raise RuntimeError(f"Unexpected live setting {name}.{key}")
            if cfg.get("enable_zmq"):
                sub = stack.enter_context(context.socket(zmq.SUB))
                sub.linger = 0
                sub.rcvhwm = 1
                sub.subscribe(b"")
                sub.connect(f"tcp://127.0.0.1:{cfg['zmq_port']}")
                sockets[name] = sub
                pending.add((name, "zmq"))
            if cfg.get("enable_webrtc") and cfg.get("webrtc_port"):
                pending.add((name, "webrtc"))
        enabled = {name for name, _ in pending}
        while pending and time.monotonic() < end:
            for name, protocol in list(pending):
                try:
                    if protocol == "zmq":
                        sub = sockets[name]
                        if not sub.poll(30) or not check_message(live[name], sub.recv_multipart()):
                            continue
                    else:
                        port = live[name]["webrtc_port"]
                        with opener.open(f"{scheme}://127.0.0.1:{port}/healthz", timeout=0.5) as res:
                            if not json.load(res)["ready"]:
                                continue
                    pending.remove((name, protocol))
                except (OSError, KeyError, ValueError):
                    continue
            if pending:
                time.sleep(0.15)
        if pending:
            if require_all or not (enabled - {name for name, _ in pending}):
                raise RuntimeError(f"Unavailable camera outputs: {sorted(pending)}")
            print(f"Partial startup. Still reconnecting: {sorted(pending)}")
        else:
            print("Ready:", ", ".join(sorted(enabled)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--config")
    source.add_argument("--profile")
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args()
    config = load_config(resolve_config(args.profile, args.config))
    ModeStore(config).restore(config)
    check(config, args.timeout, not args.allow_partial)
