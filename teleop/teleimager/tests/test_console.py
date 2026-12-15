"""Exercise the console without cameras or external listeners."""
import asyncio
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import patch, Mock

from aiohttp.test_utils import TestClient, TestServer

from teleimager.camera_console import CameraConsole, management_token
from teleimager.camera_info import identify, _video_identity
from teleimager.image_server import ImageServer
from teleimager.modes import ModeStore, camera_modes, mode_of
from test_profiles import config, FakeSensor, ports


class ModeTests(unittest.TestCase):
    def test_private_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            token = management_token(directory)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(management_token(directory), token)
            path = directory / "management.token"
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                management_token(directory)

    def test_profile_isolation_and_invalid_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = ModeStore(config("g1d"), directory)
            store.save("head_camera", (640, 480, 15))
            cfg = config("g1d")
            ModeStore(cfg, directory).restore(cfg)
            self.assertEqual(mode_of(cfg["head_camera"]), (640, 480, 15))
            self.assertNotEqual(store.path, ModeStore(config("g1"), directory).path)
            cfg = config("g1d")
            cfg["head_camera"]["serial_number"] = "another"
            self.assertNotEqual(store.path, ModeStore(cfg, directory).path)
            store.path.write_text('{"head_camera": [0, 0, "bad"]}')
            cfg = config("g1d")
            ModeStore(cfg, directory).restore(cfg)
            self.assertEqual(mode_of(cfg["head_camera"]), (1920, 1080, 30))

    def test_wrist_capture_can_queue_the_next_frame(self):
        cfg = config("g1d")
        for side in ("left", "right"):
            self.assertGreaterEqual(cfg[side + "_wrist_camera"]["buffer_size"], 2)

    def test_uvc_and_h2(self):
        camera = Mock()
        camera.cap.available_modes = [Mock(format_name=fmt, width=1280, height=480, fps=30)
                                      for fmt in ("MJPG", "YUYV")]
        self.assertEqual(camera_modes(camera, config("g1")["head_camera"]), [(1280, 480, 30)])
        defaults = ModeStore(config("h2")).defaults
        self.assertEqual(len(defaults), 4)
        self.assertNotIn("head_rgbd_camera", defaults)


class IdentityTests(unittest.TestCase):
    def test_one_three_four_and_rgbd_source_only(self):
        for key, expected in [("g1", ["head"]), ("g1d", ["head", "left_wrist", "right_wrist"]),
                              ("h2", ["head", "torso", "left_wrist", "right_wrist"])]:
            cfg = config(key)
            if key == "h2":
                cfg["head_camera"].update(enable_zmq=False, enable_webrtc=False)
            console = CameraConsole(cfg, ModeStore(cfg), key, "test")
            info = [c.describe(name) for name, c in console.channels.items()]
            self.assertEqual([c["position"] for c in info], expected)
            if key == "g1":
                self.assertEqual(info[0]["imaging_type"], "binocular")
            if key == "g1d":
                self.assertEqual(info[1]["serial_number"], "0001")
                self.assertEqual(info[1]["imaging_type"], "monocular")
            if key == "h2":
                self.assertEqual(info[0]["imaging_type"], "depth")
                self.assertTrue(info[0]["depth_enabled"])

    def test_realsense_sdk_identity_when_only_color_enabled(self):
        cfg = config("g1d")
        device = Mock()
        device.get_info.side_effect = {"serial": "000009", "name": "Example D435"}.__getitem__
        device.query_sensors.return_value = [Mock(is_depth_sensor=Mock(return_value=True))]
        rs = SimpleNamespace(camera_info=SimpleNamespace(serial_number="serial", name="name"))
        console = CameraConsole(cfg, ModeStore(cfg), "g1d", "test")
        with patch.dict("sys.modules", pyrealsense2=rs), patch(
                "teleimager.camera_console.camera_modes", return_value=[]):
            console.opened("head_camera", Mock(_device=device))
        info = console.channels["head_camera"].describe("head_camera")
        self.assertEqual((info["model"], info["serial_number"]), ("Example D435", "000009"))
        self.assertEqual(info["imaging_type"], "depth")
        self.assertFalse(info["depth_enabled"])

    def test_uvc_uses_matching_uid(self):
        devices = [{"uid": "1:1", "name": "Wrong"}, {"uid": "2:3", "name": "Stereo", "serialNumber": "007"}]
        with patch.dict("sys.modules", uvc=SimpleNamespace(device_list=lambda: devices)):
            info = identify(Mock(uid="2:3"), config("g1")["head_camera"])
        self.assertEqual((info["model"], info["serial_number"]), ("Stereo", "007"))

    def test_usb_model_fallback_and_hub_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            node = root / "video0" / "device"
            node.mkdir(parents=True)
            (node / "idVendor").write_text("0002")
            (node / "manufacturer").write_text("JSK-WDR")
            (node / "product").write_text("0002")
            (root / "serial").write_text("HUB")
            self.assertEqual(_video_identity("/dev/video0", root), ("", "0002", "JSK-WDR"))
        cfg = config("g1d")["right_wrist_camera"]
        with patch("teleimager.camera_info._video_identity", return_value=("0002", "0002", "JSK-WDR")):
            info = identify(Mock(), cfg)
            self.assertEqual((info["serial_number"], info["manufacturer"], info["model"]), ("0002", "JSK-WDR", ""))
            self.assertEqual(identify(Mock(), dict(cfg, model="Wrist A"))["model"], "Wrist A")


class ConsoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cfg = config("g1d")
        unused = ports(4)
        for name, cam in cfg.items():
            if name != "webrtc":
                cam.update(enable_webrtc=False, zmq_port=unused.pop(), image_shape=[48, 64])
        env = patch.dict(os.environ, TELEIMAGER_CONFIG_HOST="127.0.0.1",
                         TELEIMAGER_CONFIG_PORT=str(unused.pop()), TELEIMAGER_ZMQ_HOST="127.0.0.1",
                         TELEIMAGER_ZMQ_ALLOW="127.0.0.1/32")
        env.start()
        self.addCleanup(env.stop)
        self.store = ModeStore(cfg, Path(temp.name))
        self.server = ImageServer(cfg)
        self.console = CameraConsole(self.server._sensors, self.store, "G1-D", "test")
        self.server.console = self.console
        self.opens = []
        self.stop = threading.Event()
        self.client = TestClient(TestServer(self.console.app(self.stop.set)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {"Origin": "https://" + self.client.make_url("/").authority,
                        "Authorization": "Bearer test"}

        def open_camera(name, params):
            self.opens.append(name)
            if params["fps"] == 24:
                raise RuntimeError("simulated unplug")
            if params["fps"] == 60:
                params = dict(params, image_shape=[10, 20])  # driver substituted a resolution
            return FakeSensor(name, params)

        identity = patch("teleimager.camera_console.identify", return_value={})
        identity.start()
        self.addCleanup(identity.stop)
        modes = patch("teleimager.camera_console.camera_modes",
                      return_value=[(64, 48, 30), (80, 60, 15), (80, 60, 24), (80, 60, 60)])
        modes.start()
        self.addCleanup(modes.stop)
        self.server._open_camera = open_camera
        self.addCleanup(self.server.wait)
        self.addCleanup(self.server.stop)
        self.server.start()
        await self.until(lambda: all(ch.online() for ch in self.console.channels.values()))

    async def until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            await asyncio.sleep(0.03)
        self.assertTrue(predicate())

    async def change(self, mode):
        response = await self.client.post("/api/head_camera/mode", headers=self.headers, json=mode)
        self.assertEqual(response.status, 202)
        ch = self.console.channels["head_camera"]
        await self.until(lambda: not ch.pending and ch.online())
        return ch

    async def test_preview_auth_and_restart(self):
        for url in ("/", "/console.css", "/console.js", "/api/status", "/api/head_camera/frame"):
            response = await self.client.get(url)
            self.assertEqual(response.status, 200)
            if url.endswith("/frame"):
                self.assertTrue((await response.read()).startswith(b"\xff\xd8"))
        self.assertEqual((await self.client.get("/api/unknown/frame")).status, 404)
        for endpoint in ("/api/head_camera/mode", "/api/restart"):
            response = await self.client.post(endpoint, headers={"Origin": self.headers["Origin"]})
            self.assertEqual(response.status, 401)
            self.assertEqual((await self.client.post(endpoint)).status, 403)
        for bad in ([1, 2, 3], [80, 60, True], {"fps": 15}, [80, 60, 0]):
            response = await self.client.post("/api/head_camera/mode", headers=self.headers, json=bad)
            self.assertEqual(response.status, 400)
        self.assertFalse(self.stop.is_set())
        self.assertEqual((await self.client.post("/api/restart", headers=self.headers)).status, 202)
        await self.until(self.stop.is_set)

    async def test_switch_save_rollback_and_reset(self):
        ch = await self.change([80, 60, 15])
        self.assertFalse(ch.failed)
        self.assertEqual(mode_of(self.server._cam_config["head_camera"]), (80, 60, 15))
        before = self.store.path.read_bytes()
        for fps in (24, 60):
            ch = await self.change([80, 60, fps])
            self.assertTrue(ch.failed)
            self.assertEqual(mode_of(ch.cfg), (80, 60, 15))
            self.assertEqual(self.store.path.read_bytes(), before)
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            ch = await self.change([64, 48, 30])
            self.assertTrue(ch.failed)
            self.assertEqual(mode_of(ch.cfg), (80, 60, 15))
        await self.change([64, 48, 30])
        self.assertEqual(self.store.saved, {})
        for side in ("left", "right"):
            self.assertEqual(self.opens.count(side + "_wrist_camera"), 1)
