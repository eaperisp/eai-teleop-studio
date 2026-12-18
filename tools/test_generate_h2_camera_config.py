from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from tools import generate_h2_camera_config as gen
from tools.generate_h2_camera_config import build_config, selected_camera_names, selected_depth_roles


class VideoProbeTests(unittest.TestCase):
    def test_missing_utility_and_timeout_are_diagnostic(self):
        for failure, message in ((FileNotFoundError(), "v4l-utils"),
                                 (subprocess.TimeoutExpired("v4l2-ctl", 2), "超时")):
            with patch.object(gen.subprocess, "check_output", side_effect=failure):
                self.assertIn(message, gen.run_v4l2("/dev/video30")[1])

    def test_probe_preserves_formats_and_metadata_nodes(self):
        with patch.object(gen.subprocess, "check_output", side_effect=[
            "[0]: 'YUYV'\nSize: Discrete 1920x1080\n", "Type: Video Capture",
        ]):
            output, error = gen.run_v4l2("/dev/video6")
            self.assertFalse(error)
            self.assertEqual(gen.parse_formats(output)[1]["YUYV"], ((1920, 1080),))
            output, error = gen.run_v4l2("/dev/video7")
            self.assertFalse(error)
            self.assertEqual(gen.parse_formats(output), ((), {}))

    def test_list_explains_permission_denied_once(self):
        failure = subprocess.CalledProcessError(1, "v4l2-ctl", output="Failed to open /dev/video6: Permission denied")
        with patch.object(gen.subprocess, "check_output", side_effect=failure):
            _, error = gen.run_v4l2("/dev/video6")
        node = gen.VideoNode("/dev/video6", 6, 0, "1.4", "A", "", (), {}, "5000Mbps", error)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(gen, "discover_video_nodes", return_value=[node, node]), \
                patch.object(gen.sys, "argv", ["tool", "--list"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(gen.main(), 1)
        self.assertIn("kind=error", out.getvalue())
        self.assertEqual(err.getvalue().count("video 组"), 1)


class GenerateH2CameraConfigTests(unittest.TestCase):
    def test_four_serials_without_depth_only_generate_rgb(self):
        args = gen.parse_args([
            "--head-serial", "CP0X663000B7", "--torso-serial", "CP0X6630008H",
            "--left-serial", "CP0N763000SN", "--right-serial", "CP0N763000AY",
            "--color-size", "1920x1080", "--allow-missing",
        ])
        blocks = dict(build_config(args, []))
        self.assertEqual(tuple(blocks), gen.CAMERA_ORDER)
        self.assertTrue(all(block["image_shape"] == [1080, 1920] for block in blocks.values()))
        self.assertTrue(all(block["type"] == "opencv" for block in blocks.values()))

    def test_single_online_camera_does_not_require_other_serials_or_depth(self):
        node = gen.VideoNode("/dev/video6", 6, 0, "1.4", "A", "Gemini", ("YUYV",),
                             {"YUYV": ((640, 480),)}, "5000Mbps")
        for role, name in gen.ROLE_ALIASES.items():
            with self.subTest(role=role), contextlib.redirect_stderr(io.StringIO()):
                args = gen.parse_args([f"--{role}-serial", "A"])
                self.assertEqual(list(dict(build_config(args, [node]))), [name])

    def test_depth_applies_only_to_roles_with_serials(self):
        argv = ["--torso-serial", "T", "--left-serial", "L", "--allow-missing"]
        rgb = ["torso_camera", "left_wrist_camera"]
        for depth, names in (
            (["none"], rgb),
            (["head", "left"], [*rgb, "left_wrist_rgbd_camera"]),
            (["all"], ["torso_camera", "torso_rgbd_camera", "left_wrist_camera", "left_wrist_rgbd_camera"]),
        ):
            with self.subTest(depth=depth):
                args = gen.parse_args([*argv, "--depth", *depth])
                self.assertEqual(list(dict(build_config(args, []))), names)

    def test_roles_filter_and_allow_missing_never_create_placeholders(self):
        args = gen.parse_args([
            "--roles", "head", "right", "--head-serial", " ", "--left-serial", "L",
            "--right-serial", "R", "--depth", "all", "--allow-missing",
        ])
        blocks = dict(build_config(args, []))
        self.assertEqual(list(blocks), ["right_wrist_camera", "right_wrist_rgbd_camera"])
        self.assertEqual(blocks["right_wrist_rgbd_camera"]["depth"]["serial_number"], "R")

    def test_no_selected_serial_does_not_overwrite_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text("existing", encoding="utf-8")
            with patch.object(gen.sys, "argv", ["tool", "--allow-missing", "-o", str(path)]), \
                    patch.object(gen, "discover_video_nodes", return_value=[]), \
                    self.assertRaisesRegex(SystemExit, "at least one"):
                gen.main()
            self.assertEqual(path.read_text(encoding="utf-8"), "existing")

    def test_supplied_offline_camera_still_requires_allow_missing(self):
        with self.assertRaisesRegex(SystemExit, "Cannot find RGB node"):
            build_config(gen.parse_args(["--left-serial", "OFFLINE"]), [])

    def test_selected_camera_names_preserve_camera_order(self):
        self.assertEqual(selected_camera_names(["torso", "head"]), ("head_camera", "torso_camera"))

    def test_depth_role_aliases_cover_wrist_camera_names(self):
        self.assertEqual(selected_depth_roles(["left", "right"]), {"left_wrist", "right_wrist"})

    def test_requested_head_depth_is_enabled(self):
        args = Namespace(
            head_serial="head",
            torso_serial="torso",
            left_serial="left",
            right_serial="right",
            allow_missing=True,
            color_size=(1920, 1080),
            head_color_size=(1920, 1080),
            torso_color_size=(1280, 800),
            left_color_size=(640, 480),
            right_color_size=None,
            depth_size=(640, 480),
            head_depth_size=(1280, 800),
            torso_depth_size=(848, 480),
            left_depth_size=None,
            right_depth_size=None,
            color_fps=30,
            depth_fps=30,
            prefer_color_interface="1.4",
            prefer_color_index=0,
            prefer_depth_interface="1.0",
            prefer_depth_index=0,
            roles=["all"],
            depth=["head", "torso"],
        )

        blocks = dict(build_config(args, []))

        self.assertEqual(blocks["head_camera"]["image_shape"], [1080, 1920])
        self.assertEqual(blocks["torso_camera"]["image_shape"], [800, 1280])
        self.assertEqual(blocks["left_wrist_camera"]["image_shape"], [480, 640])
        self.assertEqual(blocks["right_wrist_camera"]["image_shape"], [1080, 1920])
        self.assertTrue(blocks["head_rgbd_camera"]["enable_zmq"])
        self.assertEqual(blocks["head_rgbd_camera"]["depth"]["image_shape"], [800, 1280])
        self.assertTrue(blocks["torso_rgbd_camera"]["enable_zmq"])
        self.assertEqual(blocks["torso_rgbd_camera"]["depth"]["image_shape"], [480, 848])
        self.assertNotIn("left_wrist_rgbd_camera", blocks)
        self.assertNotIn("right_wrist_rgbd_camera", blocks)

    def test_selected_roles_only_generate_requested_cameras(self):
        args = Namespace(
            head_serial="head",
            torso_serial="torso",
            left_serial=None,
            right_serial=None,
            allow_missing=True,
            color_size=(1920, 1080),
            head_color_size=None,
            torso_color_size=None,
            left_color_size=None,
            right_color_size=None,
            depth_size=(1280, 800),
            head_depth_size=None,
            torso_depth_size=None,
            left_depth_size=None,
            right_depth_size=None,
            color_fps=30,
            depth_fps=30,
            prefer_color_interface="1.4",
            prefer_color_index=0,
            prefer_depth_interface="1.0",
            prefer_depth_index=0,
            roles=["head", "torso"],
            depth=["head", "torso"],
        )

        blocks = dict(build_config(args, []))

        self.assertEqual(
            set(blocks),
            {"head_camera", "head_rgbd_camera", "torso_camera", "torso_rgbd_camera"},
        )


class CameraResetTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(gen, "USB_DEVICES", self.root))
        stack.enter_context(patch.object(gen, "USB_DRIVER", self.root / "driver"))
        stack.enter_context(patch.object(gen.os, "geteuid", return_value=1000, create=True))
        stack.enter_context(patch.object(gen.shutil, "which", side_effect=lambda name: name))
        stack.enter_context(patch.object(Path, "is_symlink", return_value=True))
        self.run_cmd = stack.enter_context(patch.object(gen.subprocess, "run"))
        self.run_cmd.return_value.returncode = 0
        self.sleep = stack.enter_context(patch.object(gen.time, "sleep"))
        self.scan = stack.enter_context(patch.object(gen, "discover_video_nodes", return_value=[]))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(self.output))

    def add_device(self, port, serial, product="0800", vendor="2bc5"):
        device = self.root / port
        device.mkdir()
        for key, value in {"idVendor": vendor, "idProduct": product, "devnum": "6", "serial": serial}.items():
            (device / key).write_text(value + "\n", encoding="ascii")
        return gen.gemini_camera(device)

    def writes(self):
        return [(Path(c.args[0][-1]).name, c.kwargs["input"])
                for c in self.run_cmd.call_args_list if "tee" in c.args[0]]

    def test_preview_includes_busy_usb_device_without_any_video_nodes(self):
        self.add_device("4-4", "BUSY")
        self.add_device("4-2.1", "HUB_CAMERA")
        self.add_device("4-1", "OTHER_MODEL", product="0801")
        self.add_device("2-1", "OTHER_VENDOR", vendor="0403")
        with patch.object(gen.GeminiCamera, "video_drivers", return_value={"usbfs"}), \
                patch.object(gen.sys, "argv", ["tool", "--reset-all", "--dry-run"]):
            self.assertEqual(gen.main(), 0)
        self.assertIn("serial=BUSY driver=usbfs", self.output.getvalue())
        self.assertIn("HUB_CAMERA", self.output.getvalue())
        self.assertNotIn("OTHER_", self.output.getvalue())
        self.run_cmd.assert_not_called()
        self.scan.assert_not_called()

    def test_resets_each_physical_device_once_and_checks_both_streams(self):
        for index, serial in enumerate(("A", "B"), start=1):
            self.add_device(f"4-{index}", serial)
            for fmt in ("MJPG", "Z16"):
                self.scan.return_value.append(gen.VideoNode(
                    f"/dev/video{len(self.scan.return_value)}", 0, 0, None, serial, "", (fmt,), {}, None))
        self.add_device("4-3", "UNRELATED", product="1234")
        self.assertEqual(gen.reset_all_cameras(False), 0)
        self.assertEqual(self.writes(), [
            ("unbind", "4-1"), ("bind", "4-1"), ("unbind", "4-2"), ("bind", "4-2")])
        self.assertIn("2/2", self.output.getvalue())
        self.scan.assert_called_once()

    def test_error_on_one_camera_does_not_skip_remaining_devices(self):
        self.add_device("4-1", "A")
        self.add_device("4-2", "B")
        def fail_first(command, **kwargs):
            if kwargs.get("input") == "4-1":
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0)
        self.run_cmd.side_effect = fail_first
        with patch.object(gen.GeminiCamera, "video_drivers", return_value={"usbfs"}):
            self.assertEqual(gen.reset_all_cameras(False), 1)
        self.assertEqual(self.writes()[-2:], [("unbind", "4-2"), ("bind", "4-2")])
        self.assertIn("fuser -v /dev/bus/usb/004/006", self.output.getvalue())

    def test_interrupted_wait_still_rebinds_camera(self):
        camera = self.add_device("4-1", "A")
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            gen.rebind_camera(camera, [])
        self.assertEqual(self.writes(), [("unbind", "4-1"), ("bind", "4-1")])

    def test_replacement_device_is_not_touched(self):
        camera = self.add_device("4-1", "A")
        (self.root / "4-1" / "serial").write_text("B", encoding="ascii")
        with self.assertRaises(RuntimeError):
            gen.rebind_camera(camera, [])
        self.run_cmd.assert_not_called()

    def test_no_targets_or_no_sudo_never_writes(self):
        self.assertEqual(gen.reset_all_cameras(False), 1)
        self.run_cmd.assert_not_called()
        self.add_device("4-1", "A")
        self.run_cmd.return_value.returncode = 1
        self.assertEqual(gen.reset_all_cameras(False), 1)
        self.assertEqual(self.writes(), [])

    def test_list_and_config_generation_cannot_accidentally_trigger_reset(self):
        for args in (["--list", "--reset-all"], ["--dry-run"], ["--reset-all", "-o", "config.yaml"], ["--res"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                gen.parse_args(args)
        self.run_cmd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
