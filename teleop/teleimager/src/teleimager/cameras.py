"""Inspect cameras and provision local profiles without editing repository YAML."""
import argparse
from collections import defaultdict
from copy import deepcopy
import json
import os
from pathlib import Path
import shlex
import ssl
import subprocess
import sys
import tempfile
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

import yaml

from .camera_info import _read, _video_identity
from .configuration import PROFILES, load_config, local_profile, resolve_config, validate_config
from .modes import STATE_DIR, ModeStore, mode_settings, realsense_modes, v4l2_modes, valid_mode

SERVICE = "eai-teleimager.service"
ROLES = {"head": "head_camera", "torso": "torso_camera",
         "left": "left_wrist_camera", "right": "right_wrist_camera"}
TYPES = {"depth": "深度", "binocular": "双目", "monocular": "单目"}


def default_mode(modes):
    """Prefer 30 Hz, then maximum pixel count. Never invent a device mode."""
    valid = [tuple(m) for m in modes if valid_mode(m)]
    if not valid:
        raise ValueError("未找到可用的采集模式")
    return max(valid, key=lambda m: (m[2] == 30, m[0] * m[1], -abs(m[2] - 30), m[0], m[2]))


def _usb_root(path):
    for parent in (path, *path.parents):
        if (parent / "idVendor").is_file():
            return parent
    return None


def _real_devices():
    try:
        import pyrealsense2 as rs
    except ImportError:
        return
    for device in rs.context().query_devices():
        try:
            color = sorted(m for m in realsense_modes(device) if valid_mode(m))
            if not color:
                continue
            root = _usb_root(Path(device.get_info(rs.camera_info.physical_port)))
            depth = any(s.is_depth_sensor() for s in device.query_sensors())
            yield dict(driver="realsense", serial_number=device.get_info(rs.camera_info.serial_number),
                       model=device.get_info(rs.camera_info.name), manufacturer="Intel",
                       port=root.name if root else "", imaging_type="depth" if depth else "monocular",
                       modes=color, rgbd_modes=sorted(realsense_modes(device, True)) if depth else [])
        except RuntimeError as exc:
            print(f"RealSense 读取失败 {exc}", file=sys.stderr)


def _video_devices(excluded):
    devices = {}
    for node in sorted(Path("/sys/class/video4linux").glob("video*")):
        interface = (node / "device").resolve()
        root = _usb_root(interface)
        if root is None or root.name in excluded or _read(node / "index") != "0":
            continue
        path = "/dev/" + node.name
        serial, product, maker = _video_identity(path)
        if "realsense" in (maker + product).lower():
            continue  # Only the SDK serial can be used to open a RealSense.
        for fmt in ("MJPG", "YUYV", "Z16 "):
            try:
                modes = sorted({m for m in v4l2_modes(path, fmt) if valid_mode(m)})
            except OSError as exc:
                print(f"{path} {exc}", file=sys.stderr)
                break
            if not modes:
                continue
            row = devices.setdefault(root.name, dict(
                driver="opencv", serial_number=serial, manufacturer=maker,
                model=product if product != serial else "", port=root.name,
                imaging_type="monocular", streams=[]))
            if fmt == "Z16 ":
                row["imaging_type"] = "depth"
            row["streams"].append(dict(fourcc=fmt, modes=modes, path=path,
                                       usb_interface=interface.name.split(":")[-1],
                                       physical_path=str(interface)))
    for device in devices.values():
        if any(s["fourcc"] != "Z16 " for s in device["streams"]):
            yield device


def _active_uvc(port):
    # PyUVC can detach the kernel driver. Ask the active service instead of
    # opening it a second time, which would interrupt an existing stream.
    try:
        tls = ssl.create_default_context(cafile=str(STATE_DIR / "cert.pem"))
        opener = build_opener(ProxyHandler({}), HTTPSHandler(context=tls))
        with opener.open(f"https://127.0.0.1:{port}/api/status", timeout=2) as r:
            return [c for c in json.load(r)["cameras"] if c["driver"] == "uvc" and c["online"]]
    except (OSError, ValueError, KeyError):
        return []


def _matches(device, cfg):
    if cfg.get("physical_path"):
        return any(s["physical_path"] == cfg["physical_path"] for s in device.get("streams", []))
    return bool(device["serial_number"] and device["serial_number"] == str(cfg.get("serial_number")))


def _color_stream(device, cfg):
    if device["driver"] == "realsense":
        modes = device["rgbd_modes"] if cfg.get("enable_depth") else device["modes"]
        return dict(fourcc="BGR8", modes=modes)
    streams = [s for s in device["streams"] if s["fourcc"] != "Z16 "]
    if cfg.get("type") == "uvc":
        streams = [s for s in streams if s["fourcc"] == "MJPG"]
    if not streams:
        raise ValueError("没有兼容的彩色流")

    def rank(stream):
        w, h, fps = default_mode(stream["modes"])
        return (fps == 30, w * h, -abs(fps - 30), stream["fourcc"] == cfg.get("fourcc", "MJPG"),
                stream["usb_interface"] == cfg.get("usb_interface"), stream["fourcc"] == "MJPG")

    return max(streams, key=rank)


def discover(config, console_port=60010):
    devices = list(_real_devices())
    devices.extend(_video_devices({d["port"] for d in devices}))
    if any(v.get("type") == "uvc" for v in config.values()):
        for cam in _active_uvc(console_port):
            if not cam["modes"] or any(_matches(d, cam) for d in devices):
                continue
            devices.append(dict(driver="uvc", serial_number=cam["serial_number"],
                                model=cam["model"], manufacturer=cam["manufacturer"], port="",
                                imaging_type=cam["imaging_type"],
                                streams=[dict(fourcc="MJPG", modes=cam["modes"], usb_interface=None,
                                              physical_path=None, path="PyUVC")]))
    enabled = ModeStore(config).defaults
    for d in devices:
        d["roles"] = [r for r, name in ROLES.items() if name in enabled and _matches(d, config[name])]
        cfg = config[ROLES[d["roles"][0]]] if len(d["roles"]) == 1 else {}
        if cfg.get("binocular"):
            d["imaging_type"] = "binocular"
        if cfg.get("imaging_type"):
            d["imaging_type"] = cfg["imaging_type"]
        d["model"] = cfg.get("model") or d["model"]
        stream = _color_stream(d, cfg)
        d["modes"] = stream["modes"]
        d["format"] = stream["fourcc"]
        d["default"] = default_mode(d["modes"]) if d["modes"] else None
    return devices


def show(devices):
    for d in devices:
        position = ",".join(d["roles"]) or "未绑定"
        print(f'[{position}] {d["model"] or "型号未上报"}  厂商 {d["manufacturer"] or "-"}  '
              f'序列号 {d["serial_number"] or "-"}  USB {d["port"] or "-"}  {TYPES[d["imaging_type"]]}')
        if d["default"]:
            w, h, fps = d["default"]
            print(f'  推荐 {w}×{h} @ {fps} FPS  {d["format"]}')
        streams = d.get("streams") or [dict(fourcc="BGR8", modes=d["modes"])]
        for stream in streams:
            sizes = defaultdict(set)
            for w, h, fps in stream["modes"]:
                sizes[w, h].add(fps)
            for (w, h), rates in sorted(sizes.items(), key=lambda item: item[0][0] * item[0][1], reverse=True):
                print(f'  {stream["fourcc"]}  {w}×{h}  {", ".join(map(str, sorted(rates)))} FPS')
    if not devices:
        print("没有发现可用相机，请检查 USB 接线、权限及驱动。", file=sys.stderr)


def _select(devices, role, cfg, explicit, single):
    if explicit:
        matches = [d for d in devices if explicit in (d["serial_number"], "usb:" + d["port"])]
    else:
        matches = [d for d in devices if _matches(d, cfg)]
        if not matches and single:
            matches = [d for d in devices if not d["roles"]]
    if len(matches) != 1:
        raise ValueError(f"{role} 找到 {len(matches)} 个候选设备，请用 --bind {role}=序列号 或 {role}=usb:端口 指定")
    device = matches[0]
    if set(device["roles"]) - {role}:
        raise ValueError(f"{role} 的设备已绑定给其他位置")
    if not device["serial_number"] or sum(
            d["serial_number"] == device["serial_number"] for d in devices) > 1:
        if not explicit or not explicit.startswith("usb:") or not device["port"]:
            raise ValueError(f"{role} 无唯一序列号，请用 --bind {role}=usb:端口 固定 USB 接口")
    return device


def _video_selector(stream, serial, by_port):
    if by_port and not stream["physical_path"]:
        raise ValueError("当前相机没有可用的 USB 物理路径")
    return dict(serial_number=serial or None, usb_interface=stream["usb_interface"], video_index=0,
                direct_video_id=not by_port, physical_path=stream["physical_path"] if by_port else None)


def plan(config, devices, replace=None, bindings=None):
    bindings = bindings or {}
    result = deepcopy(config)
    names = ModeStore(config).defaults
    roles = [r for r, name in ROLES.items() if name in names and (not replace or replace == r)]
    if not roles or set(bindings) - set(roles):
        raise ValueError("所选位置未启用或不属于本次操作")
    selected = set()
    for role in roles:
        name = ROLES[role]
        cfg = result[name]
        explicit = bindings.get(role)
        device = _select(devices, role, cfg, explicit, bool(replace))
        if id(device) in selected:
            raise ValueError("同一台相机不能绑定多个位置")
        selected.add(id(device))
        serial = device["serial_number"]
        by_port = explicit.startswith("usb:") if explicit else bool(cfg.get("physical_path"))
        stream = _color_stream(device, cfg)
        mode = default_mode(stream["modes"])
        cfg.update(mode_settings(mode))
        if not _matches(device, cfg):
            cfg.pop("model", None)
            cfg.pop("imaging_type", None)
        if device["driver"] == "realsense":
            if by_port:
                raise ValueError("RealSense 请使用 SDK 序列号绑定")
            cfg.update(type="realsense", serial_number=serial, binocular=False)
            for key in ("fourcc", "video_id", "physical_path", "usb_interface", "video_index",
                        "buffer_size", "direct_video_id"):
                cfg.pop(key, None)
        else:
            if cfg.get("enable_depth"):
                raise ValueError("新设备无法提供原有的 RealSense 深度流")
            cfg.pop("video_id", None)
            cfg.update(_video_selector(stream, serial, by_port))
            if cfg.get("type") != "uvc":
                cfg.update(type="opencv", fourcc=stream["fourcc"], buffer_size=2)
        for pair in result.values():
            if (pair.get("type") != "rgbd" or not pair.get("enable_zmq")
                    or pair.get("color_camera", "head_camera") != name):
                continue
            pair["fps"] = mode[2]
            if not pair.get("depth") and pair.get("depth_camera") == name:
                if not device.get("rgbd_modes") or not cfg.get("enable_depth"):
                    raise ValueError("新设备不满足原有 RGB-D 配置")
                continue
            depth = pair.get("depth") or result[pair.get("depth_camera", "head_depth_camera")]
            if depth.get("serial_number") != config[name].get("serial_number"):
                continue  # separately mounted depth sensor
            inputs = [s for s in device.get("streams", []) if s["fourcc"] == "Z16 "]
            if len(inputs) != 1:
                raise ValueError("新设备没有唯一的 Z16 深度流，原配置保持不变")
            dep = inputs[0]
            depth.update(_video_selector(dep, serial, by_port))
            depth.update(mode_settings(default_mode([m for m in dep["modes"] if m[2] == mode[2]])))
    validate_config(result)
    return result, {ROLES[r] for r in roles}


def _write(path, content):
    if content is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _read_file(path):
    return path.read_bytes() if path.is_file() else None


def _restart():
    subprocess.run(["sudo", "-n", "systemctl", "restart", SERVICE], check=True, timeout=75)


def _verify(config):
    from .healthcheck import check
    check(config, timeout=12)


def activate(path, previous, proposed, changed):
    """Migrate only unaffected camera overrides. Restore both files on failure."""
    old = ModeStore(previous)
    old.restore(deepcopy(previous))
    new = ModeStore(proposed)
    original, prior_modes = _read_file(path), _read_file(new.path)
    settings = {k: v for k, v in old.saved.items() if k not in changed and k in new.defaults}
    _write(path.with_suffix(".previous.yaml"), original or yaml.safe_dump(previous, sort_keys=False).encode())
    try:
        _write(new.path, json.dumps(settings).encode() if settings else None)
        _write(path, yaml.safe_dump(proposed, sort_keys=False, allow_unicode=True).encode())
        _restart()
        live = load_config(path)
        new.restore(live)
        _verify(live)
    except BaseException:
        _write(path, original)
        _write(new.path, prior_modes)
        print("验证失败，已还原配置，正在重启原服务。", file=sys.stderr)
        _restart()
        raise


def _service_env():
    env = {}
    try:
        output = subprocess.check_output(["systemctl", "show", SERVICE, "-p", "Environment", "--value"],
                                         text=True, stderr=subprocess.DEVNULL, timeout=4)
        lines = shlex.split(output)
    except (OSError, subprocess.SubprocessError):
        lines = []
    lines += _read(STATE_DIR / "server.env").splitlines()
    for line in lines:
        key, _, value = line.strip().partition("=")
        if key in ("TELEIMAGER_CONFIG", "TELEIMAGER_PROFILE", "TELEIMAGER_CONSOLE_PORT", "TELEIMAGER_CONFIG_PORT"):
            env[key] = value.strip().strip("\"'")
    return env


def main():
    parser = argparse.ArgumentParser(description="查询相机，生成本机配置或更换相机")
    parser.add_argument("action", choices=("list", "setup", "replace"), default="list", nargs="?")
    parser.add_argument("role", choices=ROLES, nargs="?")
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--bind", metavar="位置=序列号", action="append", default=[])
    parser.add_argument("--json", action="store_true", help="输出包含所有模式的 JSON")
    parser.add_argument("--apply", action="store_true", help="保存、重启机载服务并验证，默认仅预览")
    args = parser.parse_args()
    if (args.action == "replace") != bool(args.role):
        parser.error("replace 需要一个相机位置，例如 replace left")
    if args.action == "list" and (args.bind or args.apply):
        parser.error("list 只读取设备")
    if args.json and args.action != "list":
        parser.error("--json 仅用于 list")
    try:
        env = _service_env()
        active = env.get("TELEIMAGER_PROFILE", "").lower().replace("-", "")
        key = args.profile or active or "h2"
        if key not in PROFILES:
            raise ValueError("请明确指定 --profile")
        config = load_config(resolve_config(key))
        devices = discover(config, int(env.get("TELEIMAGER_CONSOLE_PORT", "60010")))
        if args.action == "list":
            if args.json:
                print(json.dumps(devices, ensure_ascii=False, indent=2))
            else:
                show(devices)
            return
        bindings = {}
        for arg in args.bind:
            role, _, value = arg.partition("=")
            if not value or role in bindings:
                raise ValueError("绑定格式应为 --bind left=0001，每个位置只能指定一次")
            bindings[role] = value
        proposed, changed = plan(config, devices, args.role, bindings)
        for name in sorted(changed):
            target = proposed[name]
            h, w = target["image_shape"]
            print(f'{name}  {config[name].get("serial_number")} -> {target.get("serial_number")}  '
                  f'{target["type"]}  {w}×{h} @ {target["fps"]} FPS')
        if not args.apply:
            print("仅预览。确认位置后加 --apply 保存并重启。")
            return
        if key != active or env.get("TELEIMAGER_CONFIG"):
            raise ValueError("机载服务配置与目标机型不一致，请核对 server.env 及 TELEIMAGER_CONFIG")
        if os.geteuid() == 0:
            raise ValueError("请使用运行相机服务的普通用户执行，勿用 sudo 启动整个程序")
        subprocess.run(["sudo", "-v"], check=True)
        os.environ["TELEIMAGER_CONFIG_PORT"] = env.get("TELEIMAGER_CONFIG_PORT", "60000")
        path = local_profile(key)
        activate(path, config, proposed, changed)
        print(f"服务已验证，使用 {path}")
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        parser.exit(1, f"操作失败 {exc}\n")


if __name__ == "__main__":
    main()
