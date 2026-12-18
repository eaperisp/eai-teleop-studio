"""Camera management helpers for the web console (相机管理).

Everything that decides YAML content goes through tools/generate_h2_camera_config.py:
the page's choices are turned into the generator's own CLI arguments, parsed with
its parser and rendered with build_config()/render_config(), so the file written
here is byte-for-byte what the CLI would write for the same arguments.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from tools import generate_h2_camera_config as gen

ROLES = ("head", "torso", "left", "right")
ROLE_CAMERA = dict(gen.ROLE_ALIASES)
CAMERA_ROLE = {camera: role for role, camera in ROLE_CAMERA.items()}
ROLE_LABELS = {role: gen.CAMERA_LABELS[camera] for role, camera in ROLE_CAMERA.items()}
GENERATOR_SCRIPT = "tools/generate_h2_camera_config.py"
CONFIG_RELATIVE = "teleop/teleimager/cam_config_server.yaml"
SERVICE_NAME = "teleimager-camera-capture.service"
USB2_SPEED = "480Mbps"
USB2_YUYV_MAX = (640, 480)
SERIAL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class CameraConfigError(ValueError):
    pass


def size_text(size: tuple[int, int] | list[int]) -> str:
    return f"{size[0]}x{size[1]}"


def parse_size_text(value: Any, field: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", str(value or "").strip().lower())
    if not match:
        raise CameraConfigError(f"{field} 格式应为 宽x高，例如 640x480")
    return int(match.group(1)), int(match.group(2))


def ports_for_role(role: str) -> dict[str, int]:
    camera = ROLE_CAMERA[role]
    zmq_port, webrtc_port = gen.COLOR_PORTS[camera]
    return {"zmq_port": zmq_port, "webrtc_port": webrtc_port, "rgbd_zmq_port": gen.RGBD_PORTS[gen.rgbd_name_for_color(camera)]}


def _pick(nodes: list[gen.VideoNode], serial: str, stream: str) -> gen.VideoNode | None:
    if stream == "color":
        return gen.pick_node(nodes, serial, stream="color", preferred_interface="1.4", preferred_index=0, preferred_size=(640, 480))
    return gen.pick_node(nodes, serial, stream="depth", preferred_interface="1.0", preferred_index=0, preferred_size=(640, 480))


def summarize_cameras(nodes: list[gen.VideoNode]) -> list[dict[str, Any]]:
    """Group V4L2 nodes by USB serial, using the same node pick as the generator."""
    serials: list[str] = []
    for node in nodes:
        if node.serial_number and node.serial_number not in serials:
            serials.append(node.serial_number)
    cameras = []
    for serial in serials:
        own = [node for node in nodes if node.serial_number == serial]
        color = _pick(nodes, serial, "color")
        depth = _pick(nodes, serial, "depth")
        speed = next((node.usb_speed for node in own if node.usb_speed), None)
        cameras.append(
            {
                "serial": serial,
                "name": next((node.name for node in own if node.name), ""),
                "usb_speed": speed,
                "usb2": speed == USB2_SPEED,
                "online": True,
                "nodes": [
                    {
                        "path": node.path,
                        "kind": "depth" if gen.is_depth_node(node) else ("rgb" if gen.is_color_node(node) else "skip"),
                        "interface": node.usb_interface,
                        "index": node.index,
                        "formats": list(node.formats),
                    }
                    for node in own
                ],
                "color": None
                if color is None
                else {
                    "path": color.path,
                    "interface": color.usb_interface,
                    "index": color.index,
                    "formats": {
                        fmt: [size_text(size) for size in color.sizes_by_format.get(fmt, ())]
                        for fmt in gen.COLOR_FORMATS
                        if color.sizes_by_format.get(fmt)
                    },
                },
                "depth": None
                if depth is None
                else {
                    "path": depth.path,
                    "interface": depth.usb_interface,
                    "index": depth.index,
                    "sizes": [size_text(size) for size in depth.sizes_by_format.get("Z16", ())],
                },
            }
        )
    return cameras


def roles_from_config(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Turn a parsed cam_config_server.yaml into page choices (defaults for the form)."""
    roles: dict[str, dict[str, Any]] = {}
    if not isinstance(config, dict):
        return roles
    for camera, role in CAMERA_ROLE.items():
        block = config.get(camera)
        if not isinstance(block, dict):
            continue
        shape = block.get("image_shape") or [480, 640]
        rgbd = config.get(gen.rgbd_name_for_color(camera))
        depth_shape = (rgbd or {}).get("depth", {}).get("image_shape") if isinstance(rgbd, dict) else None
        roles[role] = {
            "serial": str(block.get("serial_number") or ""),
            "color_size": size_text([shape[1], shape[0]]),
            "color_fps": block.get("fps", 30),
            "depth_fps": rgbd["depth"].get("fps", 30) if depth_shape else 30,
            "fourcc": str(block.get("fourcc") or "YUYV").strip().upper(),
            "zmq": bool(block.get("enable_zmq")),
            "webrtc": bool(block.get("enable_webrtc")),
            "depth": bool(isinstance(rgbd, dict) and rgbd.get("enable_zmq")),
            "depth_size": size_text([depth_shape[1], depth_shape[0]]) if depth_shape else "640x480",
        }
    # A three-camera H2 may retain a disabled torso placeholder pointing
    # at the left wrist. Only an active role owns that device in the UI.
    active_serials = {
        choice["serial"] for choice in roles.values()
        if choice["zmq"] or choice["webrtc"] or choice["depth"]
    }
    return {
        role: choice for role, choice in roles.items()
        if choice["serial"] not in active_serials or choice["zmq"] or choice["webrtc"] or choice["depth"]
    }


def normalize_roles(raw: Any) -> dict[str, dict[str, Any]]:
    """Validate the page payload; roles without a serial are unused and dropped."""
    if not isinstance(raw, dict):
        raise CameraConfigError("roles 格式不正确")
    roles: dict[str, dict[str, Any]] = {}
    for role, choice in raw.items():
        if role not in ROLES:
            raise CameraConfigError(f"未知角色: {role}")
        if not isinstance(choice, dict):
            raise CameraConfigError(f"{ROLE_LABELS[role]} 配置格式不正确")
        serial = str(choice.get("serial") or "").strip()
        if not serial:
            continue
        if not SERIAL_RE.match(serial):
            raise CameraConfigError(f"{ROLE_LABELS[role]} 序列号不合法: {serial}")
        fourcc = str(choice.get("fourcc") or "YUYV").strip().upper()
        if fourcc not in gen.COLOR_FORMATS:
            raise CameraConfigError(f"{ROLE_LABELS[role]} fourcc 只能是 {'/'.join(gen.COLOR_FORMATS)}")
        depth = bool(choice.get("depth"))
        for key in ("color_fps", "depth_fps"):
            fps = choice.get(key, 30)
            if type(fps) is not int or fps < 1:
                raise CameraConfigError(f"{ROLE_LABELS[role]} {key} 必须是正整数")
        roles[role] = {
            "serial": serial,
            "color_fps": choice.get("color_fps", 30),
            "depth_fps": choice.get("depth_fps", 30),
            "color_size": size_text(parse_size_text(choice.get("color_size"), f"{ROLE_LABELS[role]} 彩色分辨率")),
            "fourcc": fourcc,
            "zmq": bool(choice.get("zmq", True)),
            "webrtc": bool(choice.get("webrtc", True)),
            "depth": depth,
            "depth_size": size_text(parse_size_text(choice.get("depth_size") or "640x480", f"{ROLE_LABELS[role]} 深度分辨率")),
        }
    if not roles:
        raise CameraConfigError("至少需要给一个角色分配相机")
    serials = [choice["serial"] for choice in roles.values() if choice["serial"] != "UNKNOWN"]
    duplicates = sorted({serial for serial in serials if serials.count(serial) > 1})
    if duplicates:
        raise CameraConfigError(f"同一台相机不能分配给多个角色: {', '.join(duplicates)}")
    return roles


def roles_to_argv(roles: dict[str, dict[str, Any]], *, date: str, online_serials: set[str]) -> list[str]:
    """Generator CLI arguments equivalent to the page choices (without -o)."""
    ordered = [role for role in ROLES if role in roles]
    depth_roles = [role for role in ordered if roles[role]["depth"]]
    argv = ["--date", date, "--roles", *ordered, "--depth", *(depth_roles or ["none"])]
    if any(roles[role]["serial"] not in online_serials for role in ordered):
        argv.append("--allow-missing")
    for role in ordered:
        choice = roles[role]
        argv += [f"--{role}-serial", choice["serial"], f"--{role}-color-size", choice["color_size"], f"--{role}-fourcc", choice["fourcc"]]
        if choice["color_fps"] != 30:
            argv += [f"--{role}-color-fps", str(choice["color_fps"])]
        if choice["depth"]:
            argv += [f"--{role}-depth-size", choice["depth_size"]]
            if choice["depth_fps"] != 30:
                argv += [f"--{role}-depth-fps", str(choice["depth_fps"])]
    no_zmq = [role for role in ordered if not roles[role]["zmq"]]
    no_webrtc = [role for role in ordered if not roles[role]["webrtc"]]
    if no_zmq:
        argv += ["--no-zmq", *no_zmq]
    if no_webrtc:
        argv += ["--no-webrtc", *no_webrtc]
    return argv


def generator_command(argv: list[str]) -> str:
    return shlex.join(["python", GENERATOR_SCRIPT, *argv, "-o", CONFIG_RELATIVE])


def check_roles(roles: dict[str, dict[str, Any]], cameras: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Errors block saving; warnings are shown next to the preview."""
    errors: list[str] = []
    warnings: list[str] = []
    by_serial = {camera["serial"]: camera for camera in cameras}
    for role in ROLES:
        choice = roles.get(role)
        if not choice:
            continue
        label = ROLE_LABELS[role]
        camera = by_serial.get(choice["serial"])
        if camera is None:
            warnings.append(f"{label}: 相机 {choice['serial']} 当前未检测到，将按默认接口生成并等待热插拔")
            continue
        color = camera.get("color")
        if not color:
            errors.append(f"{label}: {choice['serial']} 没有可用的彩色节点")
        else:
            sizes = color["formats"].get(choice["fourcc"], [])
            if choice["color_size"] not in sizes:
                errors.append(
                    f"{label}: {choice['serial']} 的 {choice['fourcc']} 不支持 {choice['color_size']}"
                    f"（可选: {', '.join(sizes) or '无'}）"
                )
        if camera.get("usb2") and choice["fourcc"] == "YUYV":
            warnings.append(
                f"{label}: {choice['serial']} 在 USB2 (480Mbps) 上，YUYV 最高只能 {size_text(USB2_YUYV_MAX)}；"
                "需要更高分辨率请改用 MJPG"
            )
        if choice["depth"]:
            depth = camera.get("depth")
            if not depth:
                errors.append(f"{label}: {choice['serial']} 没有 Z16 深度节点")
            elif choice["depth_size"] not in depth["sizes"]:
                errors.append(f"{label}: 深度不支持 {choice['depth_size']}（可选: {', '.join(depth['sizes'])}）")
            if camera.get("usb2"):
                warnings.append(f"{label}: USB2 上同时开彩色和深度可能带宽不足，深度不会被录制，如不需要建议关闭")
    if not any(choice["zmq"] or choice["webrtc"] or choice["depth"] for choice in roles.values()):
        errors.append("至少开启一路 ZMQ、WebRTC 或 RGB-D 输出")
    if not any(choice["zmq"] for choice in roles.values()):
        warnings.append("没有任何相机开启 ZMQ，采集时不会录制任何彩色图像")
    return errors, warnings


def record_streams(blocks: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Which blocks become color_0..N in recordings (same rule as camera_preview())."""
    streams = []
    color_idx = 0
    for name, cfg in blocks:
        if cfg.get("data_format", "jpeg") != "jpeg" or not cfg.get("enable_zmq"):
            continue
        keys = [f"color_{color_idx}"]
        color_idx += 1
        if name == "head_camera" and cfg.get("binocular", False):
            keys.append(f"color_{color_idx}")
            color_idx += 1
        streams.append({"name": name, "serial": cfg.get("serial_number"), "record_colors": keys})
    return streams


def generate(roles_raw: Any, nodes: list[gen.VideoNode], *, date: str) -> dict[str, Any]:
    roles = normalize_roles(roles_raw)
    cameras = summarize_cameras(nodes)
    errors, warnings = check_roles(roles, cameras)
    argv = roles_to_argv(roles, date=date, online_serials={camera["serial"] for camera in cameras})
    log = io.StringIO()
    try:
        with contextlib.redirect_stderr(log):
            args = gen.parse_args(argv)
            blocks = gen.build_config(args, nodes)
    except SystemExit as exc:
        lines = log.getvalue().strip().splitlines()
        message = exc.code if isinstance(exc.code, str) else (lines[-1] if lines else "生成失败")
        raise CameraConfigError(f"生成器报错: {message}") from exc
    return {
        "roles": roles,
        "argv": argv,
        "command": generator_command(argv),
        "yaml": gen.render_config(blocks, date),
        "log": log.getvalue().strip().splitlines(),
        "errors": errors,
        "warnings": warnings,
        "record_streams": record_streams(blocks),
    }


def backup_and_write(config_path: Path, backup_dir: Path, text: str, *, now: datetime | None = None) -> Path | None:
    """Copy the current file to backup_dir with a timestamp, then atomically replace it."""
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    backup = None
    if config_path.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{config_path.stem}-{stamp}{config_path.suffix}"
        counter = 1
        while backup.exists():
            backup = backup_dir / f"{config_path.stem}-{stamp}-{counter}{config_path.suffix}"
            counter += 1
        backup.write_bytes(config_path.read_bytes())
    tmp = config_path.with_name(f".{config_path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, config_path)
    return backup


def service_state(service: str = SERVICE_NAME) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["systemctl", "show", service, "--property=ActiveState,SubState,ActiveEnterTimestamp"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"name": service, "active": "unknown", "error": str(exc)}
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return {
        "name": service,
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "since": props.get("ActiveEnterTimestamp", ""),
    }


def restart_service(service: str = SERVICE_NAME) -> dict[str, Any]:
    """Restart via the passwordless sudo rules (stop + start); never prompts for a password."""
    manual = f"sudo systemctl restart {service}"
    steps = []
    for action in ("stop", "start"):
        command = ["sudo", "-n", "/usr/bin/systemctl", action, service]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"success": False, "steps": steps, "error": str(exc), "manual_command": manual}
        steps.append({"command": shlex.join(command), "returncode": result.returncode, "output": (result.stdout + result.stderr).strip()})
        if result.returncode != 0:
            return {
                "success": False,
                "steps": steps,
                "error": f"{action} 失败（可能没有免密 sudo 权限），请在终端手动执行",
                "manual_command": manual,
            }
    return {"success": True, "steps": steps, "manual_command": manual}
