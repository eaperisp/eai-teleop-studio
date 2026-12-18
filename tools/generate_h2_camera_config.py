#!/usr/bin/env python3
"""Discover Orbbec V4L2 nodes and generate teleimager camera config.

Typical workflow on the camera host:

    python tools/generate_h2_camera_config.py --list
    python tools/generate_h2_camera_config.py --reset-all --dry-run
    python tools/generate_h2_camera_config.py --reset-all

    python tools/generate_h2_camera_config.py \
      --head-serial CP0T263000BE \
      --torso-serial CPCBC530002E \
      --depth head torso \
      --color-size 640x480 \
      --head-depth-size 848x480 \
      -o teleop/teleimager/cam_config_server.yaml

Only roles with a supplied serial number are generated. By default, output
is RGB-only. Add --depth head torso for selected RGB-D streams, or use
--depth all for every configured role. RGB-D streams use ZMQ by default.

RGB streams default to fourcc YUYV with ZMQ (recorded) and WebRTC enabled.
Use --fourcc / --head-fourcc ... to pick MJPG (needed above 640x480 on USB2
cameras), and --no-zmq ROLE... / --no-webrtc ROLE... to keep a role defined
but not recorded / not previewed.

The generated config uses stable selectors:
serial_number + usb_interface + video_index.
It never relies on /dev/videoX, because those numbers drift after reboot or USB
re-enumeration.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


CAMERA_ORDER = ("head_camera", "torso_camera", "left_wrist_camera", "right_wrist_camera")
CAMERA_LABELS = {
    "head_camera": "head",
    "torso_camera": "torso",
    "left_wrist_camera": "left_wrist",
    "right_wrist_camera": "right_wrist",
}

COLOR_PORTS = {
    "head_camera": (55555, 60001),
    "torso_camera": (55556, 60002),
    "left_wrist_camera": (55557, 60003),
    "right_wrist_camera": (55558, 60004),
}

RGBD_PORTS = {
    "head_rgbd_camera": 55560,
    "left_wrist_rgbd_camera": 55564,
    "right_wrist_rgbd_camera": 55565,
    "torso_rgbd_camera": 55566,
}

COLOR_FORMATS = ("YUYV", "MJPG")
DEPTH_FORMATS = ("Z16",)
BAD_COLOR_FORMATS = ("GREY", "BA81", "Z16")


@dataclass(frozen=True)
class VideoNode:
    path: str
    number: int
    index: int | None
    usb_interface: str | None
    serial_number: str | None
    name: str
    formats: tuple[str, ...]
    sizes_by_format: dict[str, tuple[tuple[int, int], ...]]
    usb_speed: str | None
    probe_error: str = ""


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""


def walk_parents(path: Path, limit: int = 12) -> Iterable[Path]:
    current = path
    for _ in range(limit):
        yield current
        if current.parent == current:
            break
        current = current.parent


def usb_serial_from_device_path(device_path: Path) -> str | None:
    for current in walk_parents(device_path):
        serial = read_text(current / "serial")
        if serial:
            return serial
    return None


def usb_speed_from_device_path(device_path: Path) -> str | None:
    for current in walk_parents(device_path):
        speed = read_text(current / "speed")
        if speed:
            return f"{speed}Mbps"
    return None


def run_v4l2(video_path: str) -> tuple[str, str]:
    """Distinguish a successful probe of a metadata node from a failed query."""
    try:
        output = subprocess.check_output(
            ["v4l2-ctl", "-d", video_path, "--list-formats-ext"],
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            env=dict(os.environ, LC_ALL="C"),
            timeout=2,
        )
    except FileNotFoundError:
        return "", "缺少 v4l2-ctl，请安装 v4l-utils。"
    except subprocess.TimeoutExpired:
        return "", "v4l2-ctl 查询格式超时。"
    except subprocess.CalledProcessError as exc:
        detail = (exc.output or "").strip()
        if "Permission denied" in detail:
            return "", "没有视频设备权限。请检查 id -nG 中的 video 组，加入后重新登录 SSH。"
        return "", detail.replace(video_path, "/dev/video*")[:180] or f"v4l2-ctl 退出码 {exc.returncode}"
    except OSError as exc:
        return "", str(exc)
    return output, ""


def parse_formats(output: str) -> tuple[tuple[str, ...], dict[str, tuple[tuple[int, int], ...]]]:
    formats: list[str] = []
    sizes_by_format: dict[str, list[tuple[int, int]]] = {}
    current_format: str | None = None

    for line in output.splitlines():
        fmt_match = re.search(r"\[\d+\]: '([^']+)'", line)
        if fmt_match:
            current_format = fmt_match.group(1).strip()
            if current_format not in formats:
                formats.append(current_format)
                sizes_by_format[current_format] = []
            continue

        size_match = re.search(r"Size:\s+Discrete\s+(\d+)x(\d+)", line)
        if size_match and current_format:
            size = (int(size_match.group(1)), int(size_match.group(2)))
            if size not in sizes_by_format[current_format]:
                sizes_by_format[current_format].append(size)

    frozen_sizes = {fmt: tuple(sizes) for fmt, sizes in sizes_by_format.items()}
    return tuple(formats), frozen_sizes


def discover_video_nodes() -> list[VideoNode]:
    root = Path("/sys/class/video4linux")
    if not root.exists():
        return []

    nodes: list[VideoNode] = []
    for sysfs_path in sorted(root.glob("video*"), key=lambda p: int(p.name[5:])):
        number = int(sysfs_path.name[5:])
        device_path = (sysfs_path / "device").resolve()
        device_name = device_path.name
        usb_interface = device_name.split(":")[-1] if ":" in device_name else None
        index_text = read_text(sysfs_path / "index")
        try:
            index = int(index_text)
        except ValueError:
            index = None
        video_path = f"/dev/{sysfs_path.name}"
        output, probe_error = run_v4l2(video_path)
        formats, sizes_by_format = parse_formats(output)
        nodes.append(
            VideoNode(
                path=video_path,
                number=number,
                index=index,
                usb_interface=usb_interface,
                serial_number=usb_serial_from_device_path(device_path),
                name=read_text(sysfs_path / "name"),
                formats=formats,
                sizes_by_format=sizes_by_format,
                usb_speed=usb_speed_from_device_path(device_path),
                probe_error=probe_error,
            )
        )
    return nodes


def has_format(node: VideoNode, expected: tuple[str, ...]) -> bool:
    return any(fmt.strip() in expected or fmt.strip().startswith(expected) for fmt in node.formats for expected in expected)


def is_color_node(node: VideoNode) -> bool:
    return any(fmt in node.formats for fmt in COLOR_FORMATS) and not any(fmt in node.formats for fmt in BAD_COLOR_FORMATS)


def is_depth_node(node: VideoNode) -> bool:
    return any(fmt.startswith("Z16") for fmt in node.formats)


def parse_size(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)x(\d+)", value.strip().lower())
    if not match:
        raise argparse.ArgumentTypeError("size must look like WIDTHxHEIGHT, for example 640x480")
    return int(match.group(1)), int(match.group(2))


def size_to_shape(size: tuple[int, int]) -> list[int]:
    width, height = size
    return [height, width]


def node_supports_size(node: VideoNode, size: tuple[int, int], preferred_formats: tuple[str, ...]) -> bool:
    for fmt in preferred_formats:
        if size in node.sizes_by_format.get(fmt, ()):
            return True
    return False


def pick_node(
    nodes: list[VideoNode],
    serial_number: str,
    *,
    stream: str,
    preferred_interface: str,
    preferred_index: int,
    preferred_size: tuple[int, int],
) -> VideoNode | None:
    candidates = [node for node in nodes if node.serial_number == serial_number]
    if stream == "color":
        candidates = [node for node in candidates if is_color_node(node)]
        preferred_formats = COLOR_FORMATS
    elif stream == "depth":
        candidates = [node for node in candidates if is_depth_node(node)]
        preferred_formats = DEPTH_FORMATS
    else:
        raise ValueError(stream)

    if not candidates:
        return None

    def score(node: VideoNode) -> tuple[int, int, int, int]:
        return (
            0 if node.usb_interface == preferred_interface else 1,
            0 if node.index == preferred_index else 1,
            0 if node_supports_size(node, preferred_size, preferred_formats) else 1,
            node.number,
        )

    return sorted(candidates, key=score)[0]


def yaml_scalar(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(str(item) for item in value) + "]"
    text = str(value)
    if text in {"YUYV", "h264", "opencv", "opencv_depth", "depth_z16", "gray16le", "uint16", "rgbd"}:
        return text
    return '"' + text.replace('"', '\\"') + '"'


def render_mapping(values: dict[str, object], indent: int = 2) -> list[str]:
    lines = []
    prefix = " " * indent
    for key, value in values.items():
        if isinstance(value, dict):
            lines.append(f"{prefix}{key}:")
            lines.extend(render_mapping(value, indent + 2))
        else:
            lines.append(f"{prefix}{key}: {yaml_scalar(value)}")
    return lines


def render_block(name: str, values: dict[str, object]) -> str:
    lines = [f"{name}:"]
    lines.extend(render_mapping(values))
    return "\n".join(lines)


def color_config(
    *,
    zmq_port: int,
    webrtc_port: int,
    serial_number: str,
    usb_interface: str,
    video_index: int,
    image_shape: list[int],
    fps: int,
    fourcc: str = "YUYV",
    enable_zmq: bool = True,
    enable_webrtc: bool = True,
) -> dict[str, object]:
    return {
        "enable_zmq": enable_zmq,
        "zmq_port": zmq_port,
        "enable_webrtc": enable_webrtc,
        "webrtc_port": webrtc_port,
        "webrtc_codec": "h264",
        "type": "opencv",
        "fourcc": fourcc,
        "direct_video_id": True,
        "usb_interface": usb_interface,
        "video_index": video_index,
        "image_shape": image_shape,
        "binocular": False,
        "fps": fps,
        "video_id": None,
        "serial_number": serial_number,
        "physical_path": None,
    }


def depth_config(
    *,
    serial_number: str,
    usb_interface: str,
    video_index: int,
    image_shape: list[int],
    fps: int,
) -> dict[str, object]:
    return {
        "type": "opencv_depth",
        "data_format": "depth_z16",
        "fourcc": "Z16 ",
        "ffmpeg_input_format": "gray16le",
        "depth_dtype": "uint16",
        "direct_video_id": True,
        "usb_interface": usb_interface,
        "video_index": video_index,
        "image_shape": image_shape,
        "binocular": False,
        "fps": fps,
        "video_id": None,
        "serial_number": serial_number,
        "physical_path": None,
    }


def rgbd_config(*, zmq_port: int, color_camera: str, depth: dict[str, object], fps: int) -> dict[str, object]:
    return {
        "enable_zmq": True,
        "zmq_port": zmq_port,
        "enable_webrtc": False,
        "webrtc_port": None,
        "type": "rgbd",
        "data_format": "rgbd",
        "color_camera": color_camera,
        "depth_dtype": "uint16",
        "fps": fps,
        "depth": depth,
    }


def rgbd_name_for_color(camera_name: str) -> str:
    label = CAMERA_LABELS[camera_name]
    return f"{label}_rgbd_camera"


def render_config(blocks: list[tuple[str, dict[str, object]]], inspected_date: str) -> str:
    header = [
        "# Capture configuration generated from V4L2 discovery.",
        f"# Device mapping was inspected on {inspected_date}.",
        "# Stable selector = serial_number + usb_interface + video_index.",
        "",
    ]
    body = "\n\n".join(render_block(name, values) for name, values in blocks)
    return "\n".join(header) + body + "\n"


def print_node_list(nodes: list[VideoNode]) -> None:
    if not nodes:
        print("No /sys/class/video4linux/video* nodes found.")
        return
    for node in nodes:
        kind = "depth" if is_depth_node(node) else ("rgb" if is_color_node(node) else "skip")
        if node.probe_error:
            kind = "error"
        sizes = []
        for fmt, fmt_sizes in node.sizes_by_format.items():
            advertised = ",".join(f"{width}x{height}" for width, height in fmt_sizes)
            if advertised:
                sizes.append(f"{fmt}:{advertised}")
        print(
            f"{node.path:12} kind={kind:5} serial={node.serial_number or '-':14} "
            f"interface={node.usb_interface or '-':4} index={node.index if node.index is not None else '-':2} "
            f"speed={node.usb_speed or '-':9} formats={','.join(node.formats) or '-'}"
        )
        if sizes:
            print(f"  sizes(all): {' | '.join(sizes)}")


USB_DEVICES = Path("/sys/bus/usb/devices")
USB_DRIVER = Path("/sys/bus/usb/drivers/usb")


@dataclass(frozen=True)
class GeminiCamera:
    port: str
    devnum: str
    serial: str

    def video_drivers(self) -> set[str]:
        drivers = set()
        for interface in USB_DEVICES.glob(f"{self.port}:*"):
            if read_text(interface / "bInterfaceClass") == "0e":
                try:
                    drivers.add((interface / "driver").readlink().name)
                except OSError:
                    pass  # Interface detached or not yet bound.
        return drivers


def gemini_camera(device: Path) -> GeminiCamera | None:
    # Match physical devices (including hub ports), never hubs or USB interfaces.
    if not re.fullmatch(r"\d+-\d+(?:\.\d+)*", device.name):
        return None
    if read_text(device / "idVendor") != "2bc5" or read_text(device / "idProduct") != "0800":
        return None
    devnum = read_text(device / "devnum")
    if not devnum.isdigit():
        return None
    return GeminiCamera(device.name, devnum, read_text(device / "serial"))


def rebind_camera(camera: GeminiCamera, sudo: list[str]) -> None:
    device = USB_DEVICES / camera.port

    def write_driver(action: str) -> None:
        # A different USB device may have been plugged into the port since discovery.
        if gemini_camera(device) != camera:
            raise RuntimeError(f"{camera.port} 设备已变化，跳过 {action}")
        subprocess.run(
            [*sudo, "tee", str(USB_DRIVER / action)],
            input=camera.port, text=True, stdout=subprocess.DEVNULL, check=True,
        )

    # Also recover a camera left unbound by an earlier interrupted reset.
    if (device / "driver").is_symlink():
        write_driver("unbind")
        try:
            time.sleep(2)
        finally:
            write_driver("bind")
    else:
        write_driver("bind")


def reset_all_cameras(dry_run: bool) -> int:
    if not USB_DEVICES.is_dir():
        print("需要在有 USB sysfs 的 Linux 相机主机上运行。", file=sys.stderr)
        return 1
    cameras = [camera for path in sorted(USB_DEVICES.iterdir()) if (camera := gemini_camera(path))]
    if not cameras:
        print("未找到 Orbbec Gemini 335 (2bc5:0800)。", file=sys.stderr)
        return 1

    for camera in cameras:
        drivers = ",".join(sorted(camera.video_drivers())) or "-"
        print(f"{camera.port} devnum={camera.devnum} serial={camera.serial or '-'} driver={drivers}")
    if dry_run:
        print(f"预览：共 {len(cameras)} 台 Gemini 335，未执行重新枚举。")
        return 0

    if not shutil.which("v4l2-ctl"):
        print("缺少 v4l2-ctl，请先安装 v4l-utils。", file=sys.stderr)
        return 1
    print(f"将逐台重新枚举 {len(cameras)} 台 Gemini 335，现有视频流会中断。", flush=True)
    sudo = [] if os.geteuid() == 0 else ["sudo"]
    if sudo and (not shutil.which("sudo") or subprocess.run(["sudo", "-v"]).returncode):
        print("需要 sudo 权限，未执行重新枚举。", file=sys.stderr)
        return 1

    failed = set()
    for camera in cameras:
        print(f"[reset] {camera.port} serial={camera.serial or '-'}", flush=True)
        try:
            rebind_camera(camera, sudo)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"[失败] {camera.port} {exc}", file=sys.stderr)
            failed.add(camera.port)

    # Allow udev to create nodes and background services to reclaim interfaces.
    time.sleep(2)
    if shutil.which("udevadm"):
        subprocess.run(["udevadm", "settle", "--timeout=5"], check=False)
    nodes = discover_video_nodes()
    for camera in cameras:
        matches = [n for n in nodes if camera.serial and n.serial_number == camera.serial]
        rgb = next((n.path for n in matches if is_color_node(n)), "-")
        depth = next((n.path for n in matches if is_depth_node(n)), "-")
        print(f"{camera.port} serial={camera.serial or '-'} RGB={rgb} depth={depth}")
        if "usbfs" in camera.video_drivers():
            bus = int(camera.port.split("-")[0])
            print(f"  USB 仍被占用，请检查 sudo fuser -v /dev/bus/usb/{bus:03d}/{int(camera.devnum):03d}")
            failed.add(camera.port)
        elif "-" in (rgb, depth):
            print("  未检测到完整的 RGB 和深度节点，请用 --list 检查。")
            failed.add(camera.port)
    print(f"重新枚举并检测到 RGB 和深度节点：{len(cameras) - len(failed)}/{len(cameras)} 台。")
    return 1 if failed else 0


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--list", action="store_true", help="Print detected video nodes and exit.")
    actions.add_argument("--reset-all", action="store_true",
                         help="Rebind all Gemini 335 USB cameras (interrupts streams) and check RGB/depth nodes.")
    parser.add_argument("--dry-run", action="store_true", help="Preview --reset-all targets without changing USB drivers.")
    parser.add_argument("-o", "--output", type=Path, help="Write generated YAML to this path. Defaults to stdout.")
    parser.add_argument("--date", default=dt.date.today().isoformat(), help="Date string for config header.")
    parser.add_argument("--allow-missing", action="store_true",
                        help="Allow offline cameras with a supplied serial. Omitted serials are always skipped.")

    parser.add_argument("--head-serial", help="Serial number for head_camera.")
    parser.add_argument("--torso-serial", help="Serial number for torso_camera.")
    parser.add_argument("--left-serial", help="Serial number for left_wrist_camera.")
    parser.add_argument("--right-serial", help="Serial number for right_wrist_camera.")
    parser.add_argument(
        "--roles",
        nargs="+",
        choices=("head", "torso", "left", "right", "all"),
        default=["all"],
        metavar="ROLE",
        help=(
            "Filter the supplied serials by role: head, torso, left, right, or all. "
            "Default: all roles with a serial number."
        ),
    )

    parser.add_argument("--color-size", type=parse_size, default=(640, 480), help="RGB size WIDTHxHEIGHT. Default: 640x480.")
    parser.add_argument("--head-color-size", type=parse_size, help="Override RGB size for head_camera.")
    parser.add_argument("--torso-color-size", type=parse_size, help="Override RGB size for torso_camera.")
    parser.add_argument("--left-color-size", type=parse_size, help="Override RGB size for left_wrist_camera.")
    parser.add_argument("--right-color-size", type=parse_size, help="Override RGB size for right_wrist_camera.")
    parser.add_argument("--depth-size", type=parse_size, default=(640, 480), help="Depth size WIDTHxHEIGHT. Default: 640x480.")
    parser.add_argument("--head-depth-size", type=parse_size, help="Override depth size for head_rgbd_camera.depth.")
    parser.add_argument("--torso-depth-size", type=parse_size, help="Override depth size for torso_rgbd_camera.depth.")
    parser.add_argument("--left-depth-size", type=parse_size, help="Override depth size for left_wrist_rgbd_camera.depth.")
    parser.add_argument("--right-depth-size", type=parse_size, help="Override depth size for right_wrist_rgbd_camera.depth.")
    parser.add_argument("--fourcc", choices=COLOR_FORMATS, default="YUYV", help="RGB fourcc. Default: YUYV.")
    parser.add_argument("--head-fourcc", choices=COLOR_FORMATS, help="Override RGB fourcc for head_camera.")
    parser.add_argument("--torso-fourcc", choices=COLOR_FORMATS, help="Override RGB fourcc for torso_camera.")
    parser.add_argument("--left-fourcc", choices=COLOR_FORMATS, help="Override RGB fourcc for left_wrist_camera.")
    parser.add_argument("--right-fourcc", choices=COLOR_FORMATS, help="Override RGB fourcc for right_wrist_camera.")
    parser.add_argument(
        "--no-zmq",
        nargs="+",
        choices=("head", "torso", "left", "right"),
        default=[],
        metavar="ROLE",
        help="RGB roles to generate with enable_zmq: false (not recorded).",
    )
    parser.add_argument(
        "--no-webrtc",
        nargs="+",
        choices=("head", "torso", "left", "right"),
        default=[],
        metavar="ROLE",
        help="RGB roles to generate with enable_webrtc: false (no browser/XR preview).",
    )
    parser.add_argument("--color-fps", type=int, default=30)
    parser.add_argument("--depth-fps", type=int, default=30)
    for role in ROLE_ALIASES:
        parser.add_argument(f"--{role}-color-fps", type=int, help=f"Override RGB frame rate for {role}.")
        parser.add_argument(f"--{role}-depth-fps", type=int, help=f"Override depth frame rate for {role}.")

    parser.add_argument("--prefer-color-interface", default="1.4")
    parser.add_argument("--prefer-color-index", type=int, default=0)
    parser.add_argument("--prefer-depth-interface", default="1.0")
    parser.add_argument("--prefer-depth-index", type=int, default=0)
    parser.add_argument(
        "--depth",
        nargs="+",
        choices=("none", "head", "torso", "left", "right", "all"),
        default=["none"],
        metavar="ROLE",
        help=(
            "RGB-D camera roles to generate and enable: none, head, torso, left, right, or all. "
            "Only configured roles are included. Example: --depth head torso. Default: none."
        ),
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = make_parser()
    args = parser.parse_args(argv)
    if args.dry_run and not args.reset_all:
        parser.error("--dry-run requires --reset-all")
    if args.reset_all and args.output:
        parser.error("--reset-all cannot be combined with --output")
    return args


ROLE_ALIASES = {
    "head": "head_camera",
    "torso": "torso_camera",
    "left": "left_wrist_camera",
    "right": "right_wrist_camera",
}


def selected_camera_names(value: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    values = {value} if isinstance(value, str) else set(value)
    if "all" in values:
        if len(values) > 1:
            raise SystemExit("--roles all cannot be combined with other camera roles.")
        return CAMERA_ORDER
    selected = {ROLE_ALIASES[role] for role in values}
    return tuple(name for name in CAMERA_ORDER if name in selected)


def selected_depth_roles(value: str | list[str] | tuple[str, ...]) -> set[str]:
    values = {value} if isinstance(value, str) else set(value)
    if "none" in values and len(values) > 1:
        raise SystemExit("--depth none cannot be combined with other camera roles.")
    if "all" in values:
        return set(CAMERA_LABELS.values())
    return {CAMERA_LABELS[ROLE_ALIASES[role]] for role in values if role != "none"}


def build_config(args: argparse.Namespace, nodes: list[VideoNode]) -> list[tuple[str, dict[str, object]]]:
    camera_names = selected_camera_names(getattr(args, "roles", ["all"]))
    role_names = {camera: role for role, camera in ROLE_ALIASES.items()}
    serials = {}
    for name in camera_names:
        serial = (getattr(args, f"{role_names[name]}_serial", None) or "").strip()
        if serial:
            serials[name] = serial
    if not serials:
        raise SystemExit("Provide at least one selected camera serial: --head-serial, --torso-serial, --left-serial or --right-serial.")
    depth_roles = selected_depth_roles(args.depth)

    blocks: list[tuple[str, dict[str, object]]] = []
    color_size_overrides = {
        "head_camera": getattr(args, "head_color_size", None),
        "torso_camera": getattr(args, "torso_color_size", None),
        "left_wrist_camera": getattr(args, "left_color_size", None),
        "right_wrist_camera": getattr(args, "right_color_size", None),
    }
    depth_size_overrides = {
        "head_camera": getattr(args, "head_depth_size", None),
        "torso_camera": getattr(args, "torso_depth_size", None),
        "left_wrist_camera": getattr(args, "left_depth_size", None),
        "right_wrist_camera": getattr(args, "right_depth_size", None),
    }
    fourcc_overrides = {
        "head_camera": getattr(args, "head_fourcc", None),
        "torso_camera": getattr(args, "torso_fourcc", None),
        "left_wrist_camera": getattr(args, "left_fourcc", None),
        "right_wrist_camera": getattr(args, "right_fourcc", None),
    }
    no_zmq = {ROLE_ALIASES[role] for role in getattr(args, "no_zmq", None) or ()}
    no_webrtc = {ROLE_ALIASES[role] for role in getattr(args, "no_webrtc", None) or ()}
    for camera_name, serial in serials.items():
        role = role_names[camera_name]
        with_depth = CAMERA_LABELS[camera_name] in depth_roles
        color_fps = getattr(args, f"{role}_color_fps", None)
        depth_fps = getattr(args, f"{role}_depth_fps", None)
        color_fps = args.color_fps if color_fps is None else color_fps
        depth_fps = args.depth_fps if depth_fps is None else depth_fps
        if color_fps < 1 or (with_depth and depth_fps < 1):
            raise SystemExit(f"{role}: frame rates must be positive integers")
        color_size = color_size_overrides[camera_name] or args.color_size
        fourcc = fourcc_overrides[camera_name] or getattr(args, "fourcc", None) or "YUYV"
        color_node = pick_node(
            nodes,
            serial,
            stream="color",
            preferred_interface=args.prefer_color_interface,
            preferred_index=args.prefer_color_index,
            preferred_size=color_size,
        )
        if color_node is None:
            if not args.allow_missing:
                raise SystemExit(f"Cannot find RGB node for {camera_name} serial={serial}. Run --list to inspect devices.")
            usb_interface = args.prefer_color_interface
            video_index = args.prefer_color_index
        else:
            usb_interface = color_node.usb_interface or args.prefer_color_interface
            video_index = color_node.index if color_node.index is not None else args.prefer_color_index
            print(
                f"[pick] {camera_name}: {serial} -> {color_node.path} "
                f"interface={usb_interface} index={video_index} speed={color_node.usb_speed or '-'} "
                f"formats={','.join(color_node.formats) or '-'}",
                file=sys.stderr,
            )
            if not node_supports_size(color_node, color_size, (fourcc,)):
                print(
                    f"[warn] {camera_name}: selected node does not advertise {color_size[0]}x{color_size[1]} "
                    f"for {fourcc}; check v4l2-ctl before starting service.",
                    file=sys.stderr,
                )

        zmq_port, webrtc_port = COLOR_PORTS[camera_name]
        blocks.append(
            (
                camera_name,
                color_config(
                    zmq_port=zmq_port,
                    webrtc_port=webrtc_port,
                    serial_number=serial,
                    usb_interface=usb_interface,
                    video_index=video_index,
                    image_shape=size_to_shape(color_size),
                    fps=color_fps,
                    fourcc=fourcc,
                    enable_zmq=camera_name not in no_zmq,
                    enable_webrtc=camera_name not in no_webrtc,
                ),
            )
        )

        if with_depth:
            rgbd_name = rgbd_name_for_color(camera_name)
            depth_size = depth_size_overrides[camera_name] or args.depth_size
            depth_node = pick_node(
                nodes,
                serial,
                stream="depth",
                preferred_interface=args.prefer_depth_interface,
                preferred_index=args.prefer_depth_index,
                preferred_size=depth_size,
            )
            if depth_node is None:
                if not args.allow_missing:
                    raise SystemExit(f"Cannot find Z16 depth node for {rgbd_name}.depth serial={serial}. Run --list to inspect devices.")
                depth_interface = args.prefer_depth_interface
                depth_index = args.prefer_depth_index
            else:
                depth_interface = depth_node.usb_interface or args.prefer_depth_interface
                depth_index = depth_node.index if depth_node.index is not None else args.prefer_depth_index
                print(
                    f"[pick] {rgbd_name}.depth: {serial} -> {depth_node.path} "
                    f"interface={depth_interface} index={depth_index} speed={depth_node.usb_speed or '-'} "
                    f"formats={','.join(depth_node.formats) or '-'}",
                    file=sys.stderr,
                )
                if not node_supports_size(depth_node, depth_size, DEPTH_FORMATS):
                    print(
                        f"[warn] {rgbd_name}.depth: selected node does not advertise {depth_size[0]}x{depth_size[1]} "
                        "for Z16; check v4l2-ctl before starting service.",
                        file=sys.stderr,
                    )

            blocks.append(
                (
                    rgbd_name,
                    rgbd_config(
                        zmq_port=RGBD_PORTS[rgbd_name],
                        color_camera=camera_name,
                        depth=depth_config(
                            serial_number=serial,
                            usb_interface=depth_interface,
                            video_index=depth_index,
                            image_shape=size_to_shape(depth_size),
                            fps=depth_fps,
                        ),
                        fps=min(color_fps, depth_fps),
                    ),
                )
            )

    return blocks


def main() -> int:
    args = parse_args()
    if args.reset_all:
        return reset_all_cameras(args.dry_run)
    nodes = discover_video_nodes()
    failures = Counter(node.probe_error for node in nodes if node.probe_error)
    for error, count in failures.items():
        print(f"[警告] {count} 个视频节点查询失败。{error}", file=sys.stderr)
    if args.list:
        print_node_list(nodes)
        return int(bool(failures) and not any(node.formats for node in nodes))

    blocks = build_config(args, nodes)
    yaml_text = render_config(blocks, args.date)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(yaml_text, encoding="utf-8")
        print(f"Wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(yaml_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
