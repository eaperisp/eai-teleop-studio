"""Read hardware identity once per open without starting any extra streams."""
from pathlib import Path


def _read(path):
    try:
        return path.read_text(encoding="utf8", errors="replace").strip()
    except OSError:
        return ""


def _video_identity(video_path, root=Path("/sys/class/video4linux")):
    node = root / Path(video_path).name
    device = (node / "device").resolve()
    for parent in (device, *device.parents):
        if (parent / "idVendor").exists():
            # Stop at this USB device. A hub's serial is not a camera identity.
            return _read(parent / "serial"), _read(parent / "product"), _read(parent / "manufacturer")
    return "", _read(node / "name"), ""


def identify(camera, cfg):
    driver = cfg.get("type", "uvc").lower()
    serial = product = manufacturer = ""
    depth = False
    if driver == "realsense":
        import pyrealsense2 as rs
        device = camera._device
        # D435 SDK and USB serials can differ. Use the same ID as enable_device.
        serial = device.get_info(rs.camera_info.serial_number)
        product = device.get_info(rs.camera_info.name)
        depth = any(sensor.is_depth_sensor() for sensor in device.query_sensors())
    elif driver == "opencv":
        serial, product, manufacturer = _video_identity(camera._video_path)
    elif driver == "uvc":
        import uvc
        device = next((d for d in uvc.device_list() if d["uid"] == camera.uid), {})
        serial = device.get("serialNumber")
        product = device.get("name")
        manufacturer = device.get("manufacturer")

    serial = str(serial or cfg.get("serial_number") or "").strip()
    model = str(product or "").strip()
    # Some wrist cameras repeat the serial as the USB product descriptor.
    if model == serial:
        model = ""
    return dict(serial_number=serial, model=cfg.get("model") or model,
                manufacturer=str(manufacturer or "").strip(), depth_capable=depth)
