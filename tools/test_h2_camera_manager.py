from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from tools import generate_h2_camera_config as gen
from teleop_web import camera_manager as cm


def node(number, serial, interface, index, formats, speed="5000Mbps"):
    return gen.VideoNode(
        path=f"/dev/video{number}",
        number=number,
        index=index,
        usb_interface=interface,
        serial_number=serial,
        name="Orbbec Gemini 335",
        formats=tuple(formats),
        sizes_by_format={fmt: tuple(sizes) for fmt, sizes in formats.items()},
        usb_speed=speed,
    )


FULL = [(640, 480), (1280, 720), (1920, 1080)]
DEPTH = [(640, 480), (1280, 800)]
NODES = [
    node(0, "CAM_USB3", "1.0", 0, {"Z16": DEPTH}),
    node(2, "CAM_USB3", "1.0", 2, {"GREY": DEPTH}),
    node(6, "CAM_USB3", "1.4", 0, {"YUYV": FULL, "MJPG": FULL}),
    node(8, "CAM_USB2", "1.0", 0, {"Z16": DEPTH}, speed="480Mbps"),
    node(14, "CAM_USB2", "1.4", 0, {"YUYV": [(640, 480)], "MJPG": FULL}, speed="480Mbps"),
]


def cli_yaml(argv):
    with contextlib.redirect_stderr(io.StringIO()):
        args = gen.parse_args(argv)
        return gen.render_config(gen.build_config(args, NODES), args.date)


class SummarizeCamerasTests(unittest.TestCase):
    def test_groups_nodes_by_serial_and_flags_usb2(self):
        cameras = {camera["serial"]: camera for camera in cm.summarize_cameras(NODES)}
        self.assertEqual(list(cameras), ["CAM_USB3", "CAM_USB2"])
        self.assertFalse(cameras["CAM_USB3"]["usb2"])
        self.assertTrue(cameras["CAM_USB2"]["usb2"])
        self.assertEqual(cameras["CAM_USB2"]["color"]["formats"]["YUYV"], ["640x480"])
        self.assertEqual(cameras["CAM_USB2"]["color"]["path"], "/dev/video14")
        self.assertEqual(cameras["CAM_USB3"]["depth"]["sizes"], ["640x480", "1280x800"])


class RolesTests(unittest.TestCase):
    def test_unassigned_roles_are_dropped_and_duplicates_rejected(self):
        roles = cm.normalize_roles({"head": {"serial": "A", "color_size": "640x480"}, "torso": {"serial": ""}})
        self.assertEqual(list(roles), ["head"])
        with self.assertRaises(cm.CameraConfigError):
            cm.normalize_roles({"head": {"serial": "A", "color_size": "640x480"}, "left": {"serial": "A", "color_size": "640x480"}})
        with self.assertRaises(cm.CameraConfigError):
            cm.normalize_roles({"torso": {"serial": ""}})

    def test_roles_to_argv_matches_generator_flags(self):
        roles = cm.normalize_roles(
            {
                "left": {"serial": "CAM_USB2", "color_size": "1280x720", "fourcc": "MJPG", "zmq": True, "webrtc": False},
                "head": {"serial": "CAM_USB3", "color_size": "1920x1080", "depth": True, "depth_size": "1280x800"},
            }
        )
        argv = cm.roles_to_argv(roles, date="2026-10-19", online_serials={"CAM_USB3", "CAM_USB2"})
        self.assertEqual(argv[:7], ["--date", "2026-10-19", "--roles", "head", "left", "--depth", "head"])
        self.assertNotIn("--allow-missing", argv)
        self.assertEqual(argv[-2:], ["--no-webrtc", "left"])
        self.assertIn("--allow-missing", cm.roles_to_argv(roles, date="d", online_serials={"CAM_USB3"}))

    def test_roles_from_config_round_trip(self):
        roles = {
            "head": {"serial": "CAM_USB3", "color_size": "1920x1080", "fourcc": "YUYV", "zmq": True, "webrtc": True, "depth": True, "depth_size": "1280x800"},
            "torso": {"serial": "CAM_USB2", "color_size": "1280x720", "fourcc": "MJPG", "zmq": False, "webrtc": True, "depth": False, "depth_size": "640x480"},
        }
        import yaml

        result = cm.generate(roles, NODES, date="2026-10-19")
        self.assertEqual(cm.roles_from_config(yaml.safe_load(result["yaml"])), cm.normalize_roles(roles))

    def test_mixed_fps_survive_web_and_cli_round_trip(self):
        import yaml
        roles = {
            "head": {"serial": "CAM_USB3", "color_size": "1920x1080", "depth": True, "depth_fps": 25},
            "left": {"serial": "CAM_USB2", "color_size": "1280x720", "fourcc": "MJPG", "color_fps": 15},
        }
        result = cm.generate(roles, NODES, date="2026-12-18")
        config = yaml.safe_load(result["yaml"])
        self.assertEqual(config["head_camera"]["fps"], 30)
        self.assertEqual(config["left_wrist_camera"]["fps"], 15)
        self.assertEqual(config["head_rgbd_camera"]["fps"], 25)
        self.assertEqual(cm.roles_from_config(config), cm.normalize_roles(roles))
        self.assertEqual(result["yaml"], cli_yaml(result["argv"]))

    def test_disabled_torso_placeholder_does_not_claim_active_wrist(self):
        config = {
            "torso_camera": {"serial_number": "shared", "enable_zmq": False, "enable_webrtc": False},
            "left_wrist_camera": {"serial_number": "shared", "enable_zmq": True, "fps": 15},
        }
        roles = cm.normalize_roles(cm.roles_from_config(config))
        self.assertEqual(list(roles), ["left"])
        self.assertEqual(roles["left"]["color_fps"], 15)
        config["torso_camera"]["enable_webrtc"] = True
        with self.assertRaises(cm.CameraConfigError):
            cm.normalize_roles(cm.roles_from_config(config))

    def test_invalid_rate_and_empty_output_are_rejected(self):
        head = {"serial": "A", "color_size": "640x480", "zmq": False, "webrtc": False}
        for rate in (False, 0, -1, 15.2):
            with self.assertRaises(cm.CameraConfigError):
                cm.normalize_roles({"head": dict(head, color_fps=rate)})
        self.assertTrue(cm.generate({"head": head}, [], date="2026-12-18")["errors"])


class CheckRolesTests(unittest.TestCase):
    def test_usb2_yuyv_warns_and_unsupported_size_errors(self):
        cameras = cm.summarize_cameras(NODES)
        roles = cm.normalize_roles({"left": {"serial": "CAM_USB2", "color_size": "1920x1080", "fourcc": "YUYV"}})
        errors, warnings = cm.check_roles(roles, cameras)
        self.assertTrue(any("1920x1080" in error for error in errors))
        self.assertTrue(any("MJPG" in warning for warning in warnings))

        roles = cm.normalize_roles({"left": {"serial": "CAM_USB2", "color_size": "1920x1080", "fourcc": "MJPG"}})
        errors, warnings = cm.check_roles(roles, cameras)
        self.assertEqual(errors, [])
        self.assertFalse(any("YUYV" in warning for warning in warnings))

    def test_offline_serial_is_warning_only(self):
        roles = cm.normalize_roles({"right": {"serial": "CAM_OFFLINE", "color_size": "640x480"}})
        errors, warnings = cm.check_roles(roles, cm.summarize_cameras(NODES))
        self.assertEqual(errors, [])
        self.assertTrue(any("未检测到" in warning for warning in warnings))


class GenerateTests(unittest.TestCase):
    def test_generated_yaml_equals_cli_output(self):
        roles = {
            "head": {"serial": "CAM_USB3", "color_size": "1920x1080", "fourcc": "YUYV", "depth": True, "depth_size": "1280x800"},
            "left": {"serial": "CAM_USB2", "color_size": "1280x720", "fourcc": "MJPG", "webrtc": False},
            "right": {"serial": "CAM_OFFLINE", "color_size": "640x480", "zmq": False},
        }
        result = cm.generate(roles, NODES, date="2026-10-19")
        self.assertEqual(result["yaml"], cli_yaml(result["argv"]))
        self.assertIn('fourcc: "MJPG"', result["yaml"])
        self.assertEqual(
            [(item["name"], item["record_colors"]) for item in result["record_streams"]],
            [("head_camera", ["color_0"]), ("left_wrist_camera", ["color_1"])],
        )

    def test_default_flags_keep_previous_generator_output(self):
        argv = ["--date", "2026-10-19", "--roles", "head", "--head-serial", "CAM_USB3", "--depth", "none"]
        text = cli_yaml(argv)
        self.assertIn("  enable_zmq: true\n", text)
        self.assertIn("  enable_webrtc: true\n", text)
        self.assertIn("  fourcc: YUYV\n", text)


class RecordStreamsTests(unittest.TestCase):
    def test_skips_disabled_and_non_jpeg_blocks(self):
        blocks = [
            ("head_camera", {"enable_zmq": True}),
            ("head_rgbd_camera", {"enable_zmq": True, "data_format": "rgbd"}),
            ("torso_camera", {"enable_zmq": False}),
            ("left_wrist_camera", {"enable_zmq": True}),
        ]
        self.assertEqual([item["record_colors"] for item in cm.record_streams(blocks)], [["color_0"], ["color_1"]])


class BackupAndWriteTests(unittest.TestCase):
    def test_backs_up_existing_file_with_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "cam_config_server.yaml"
            config.write_text("old\n", encoding="utf-8")
            now = datetime(2026, 10, 19, 12, 30, 5)
            backup = cm.backup_and_write(config, Path(tmp) / "backups", "new\n", now=now)
            self.assertEqual(backup.name, "cam_config_server-20261019_123005.yaml")
            self.assertEqual(backup.read_text(encoding="utf-8"), "old\n")
            self.assertEqual(config.read_text(encoding="utf-8"), "new\n")
            second = cm.backup_and_write(config, Path(tmp) / "backups", "newer\n", now=now)
            self.assertNotEqual(second, backup)
            self.assertEqual(second.read_text(encoding="utf-8"), "new\n")


if __name__ == "__main__":
    unittest.main()
