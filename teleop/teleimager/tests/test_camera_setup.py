"""Hardware-independent maintenance and backpressure tests."""
from pathlib import Path
import queue
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np

from teleimager import cameras
from teleimager.configuration import PROFILES, load_config
from teleimager.image_client import LatestQueue, ZMQ_SubscriberThread
from teleimager.image_server import ImageServer, OpenCVCamera, RealSenseCamera, WebRTC_PublisherThread
from teleimager.modes import ModeStore, mode_of


class LatestTests(unittest.TestCase):
    def test_stalled_output_and_rtc(self):
        slot = LatestQueue()
        seen = []
        stalled, resume, done = threading.Event(), threading.Event(), threading.Event()

        def forward(name, cfg, frame):
            seen.append(frame)
            if frame == 0:
                stalled.set()
                resume.wait(3)
            else:
                done.set()

        server = Mock(_forward=forward)
        thread = threading.Thread(target=ImageServer._output_worker, args=(server, "test", {}, slot), daemon=True)
        thread.start()
        slot.put_nowait(0)
        self.assertTrue(stalled.wait(2))
        pub = WebRTC_PublisherThread(0)
        for i in range(1, 501):
            slot.put_nowait(i)
            pub.send(i)
        resume.set()
        self.assertTrue(done.wait(2))
        slot.put_nowait(None)
        thread.join(2)
        self.assertEqual(seen, [0, 500])
        self.assertEqual(pub._frame_queue.get_nowait()[1], 500)
        with self.assertRaises(queue.Empty):
            pub._frame_queue.get_nowait()

    def test_rgbd_decode_skips_intermediate_packets(self):
        started, resume, ready = threading.Event(), threading.Event(), threading.Event()
        seen = []
        sub = ZMQ_SubscriberThread("127.0.0.1", 1, request_bgr=True, data_format="rgbd")
        try:
            def decode(parts):
                seen.append(parts)
                if parts[0] == 0:
                    started.set()
                    resume.wait(2)
                else:
                    ready.set()
            sub._decode_rgbd_parts = decode
            sub._bgr_decode_queue.put_nowait((0, 0, 0))
            self.assertTrue(started.wait(2))
            for i in range(1, 101):
                sub._bgr_decode_queue.put_nowait((i, i, i))
            resume.set()
            self.assertTrue(ready.wait(2))
            self.assertEqual(seen, [(0, 0, 0), (100, 100, 100)])
        finally:
            sub.stop()

    def test_yuyv_packed_uint16_and_byte_channels(self):
        packed = np.array([[[16, 128], [235, 128]]], dtype=np.uint8)
        camera = RealSenseCamera.__new__(RealSenseCamera)
        camera._enable_depth = False
        camera.unitask_rgbd = None
        camera._yuyv = True
        camera._img_shape = (1, 2)
        camera._ready = threading.Event()
        camera.pipeline = Mock()
        color = camera.pipeline.wait_for_frames.return_value.get_color_frame.return_value
        for view in (packed, packed.view(np.uint16).reshape(1, 2)):
            color.get_data.return_value = view
            camera._update_frame()
            np.testing.assert_array_equal(camera.get_bgr_frame(), cv2.cvtColor(packed, cv2.COLOR_YUV2BGR_YUY2))
            self.assertIsNone(camera.capture.rgbd)

        # The optional publisher receives the same SDK acquisition as the color frame.
        camera.unitask_rgbd = Mock()
        camera._update_frame()
        frames = camera.pipeline.wait_for_frames.return_value
        camera.unitask_rgbd.sample.assert_called_once_with(frames, color)
        self.assertIs(camera.capture.rgbd, camera.unitask_rgbd.sample.return_value)

    def test_mjpg_padding_and_truncation(self):
        image = b"\xff\xd8abc\xff\xd9"
        self.assertEqual(OpenCVCamera._jpeg_payload(np.frombuffer(image + b"\0\0", np.uint8)), image)
        self.assertIsNone(OpenCVCamera._jpeg_payload(np.frombuffer(image[:-1], np.uint8)))


def wrist(sn, port, roles):
    return dict(driver="opencv", serial_number=sn, port=port, roles=roles,
                streams=[dict(physical_path="/sys/" + port, usb_interface="1.0",
                              fourcc="MJPG", modes=[(640, 480, 60), (1920, 1080, 30)])])


class CameraSetupTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(PROFILES["g1d"])
        self.rs = dict(driver="realsense", serial_number="123456", port="2-2", roles=[],
                       modes=[(1920, 1080, 30)], rgbd_modes=[(640, 480, 30)])
        self.left = wrist("0001", "1-2", ["left"])
        self.right = wrist("0002", "1-3", ["right"])

    def test_fps_and_resolution(self):
        choose = cameras.default_mode
        self.assertEqual(choose([(3840, 2160, 15), (640, 480, 30), (1920, 1080, 30)]), (1920, 1080, 30))
        self.assertEqual(choose([(640, 480, 15), (1280, 720, 60)]), (1280, 720, 60))
        with self.assertRaises(ValueError):
            choose([])

    def test_30fps_can_require_a_different_pixel_format(self):
        self.left["streams"].append(dict(physical_path="/sys/1-2", usb_interface="1.0", fourcc="YUYV",
                                          modes=[(1920, 1080, 5), (800, 600, 30)]))
        self.cfg["left_wrist_camera"]["fourcc"] = "YUYV"
        proposed, _ = cameras.plan(self.cfg, [self.left], "left")
        self.assertEqual(proposed["left_wrist_camera"]["fourcc"], "MJPG")

    def test_replace_only_one_and_keep_ports(self):
        new, roles = cameras.plan(self.cfg, [self.left, self.right, self.rs], "head")
        self.assertEqual(roles, {"head_camera"})
        self.assertEqual(new["head_camera"]["serial_number"], "123456")
        self.assertEqual(new["head_camera"]["zmq_port"], 55555)
        self.assertEqual(mode_of(new["head_camera"]), (1920, 1080, 30))
        self.assertEqual(new["left_wrist_camera"], self.cfg["left_wrist_camera"])

    def test_reject_role_collision_and_ambiguous_replacement(self):
        candidates = [self.right, wrist("0007", "1-7", []), wrist("0008", "1-8", [])]
        for bindings in ({}, {"left": "0002"}, {"left": "missing"}):
            with self.assertRaises(ValueError):
                cameras.plan(self.cfg, candidates, "left", bindings)
        cfg, _ = cameras.plan(self.cfg, candidates, "left", {"left": "0008"})
        self.assertEqual(cfg["left_wrist_camera"]["serial_number"], "0008")

    def test_no_serial_requires_port(self):
        missing = wrist("", "1-7", [])
        with self.assertRaises(ValueError):
            cameras.plan(self.cfg, [missing], "left")
        cfg, _ = cameras.plan(self.cfg, [missing], "left", {"left": "usb:1-7"})
        self.assertEqual(cfg["left_wrist_camera"]["physical_path"], "/sys/1-7")

    def test_h2_depth_binding(self):
        cfg = load_config(PROFILES["h2"])
        device = wrist("CP-NEW", "1-3", [])
        with self.assertRaises(ValueError):
            cameras.plan(cfg, [device], "head")
        device["streams"].append(dict(fourcc="Z16 ", modes=[(1280, 800, 30)],
                                      usb_interface="1.2", physical_path="/sys/depth"))
        new, _ = cameras.plan(cfg, [device], "head")
        self.assertEqual(new["head_rgbd_camera"]["depth"]["serial_number"], "CP-NEW")
        self.assertEqual(new["head_rgbd_camera"]["depth"]["usb_interface"], "1.2")

    def test_apply_and_failure_restore_with_mode_migration(self):
        with TemporaryDirectory() as tmp, patch("teleimager.cameras._restart") as restart, \
                patch("teleimager.cameras._verify") as verify, \
                patch("teleimager.cameras.ModeStore", side_effect=lambda cfg: ModeStore(cfg, Path(tmp))):
            path = Path(tmp) / "profile.yaml"
            old = ModeStore(self.cfg, Path(tmp))
            old.save("left_wrist_camera", (800, 600, 30))
            old.save("head_camera", (640, 480, 15))
            replacement, changed = cameras.plan(self.cfg, [self.rs], "head")
            verify.side_effect = RuntimeError("no frames")
            with self.assertRaises(RuntimeError):
                cameras.activate(path, self.cfg, replacement, changed)
            self.assertEqual(restart.call_count, 2)
            self.assertFalse(path.exists())
            self.assertFalse(ModeStore(replacement, Path(tmp)).path.exists())
            verify.side_effect = None
            cameras.activate(path, self.cfg, replacement, changed)
            live = verify.call_args.args[0]
            self.assertEqual(mode_of(live["left_wrist_camera"]), (800, 600, 30))
            self.assertEqual(mode_of(live["head_camera"]), (1920, 1080, 30))
