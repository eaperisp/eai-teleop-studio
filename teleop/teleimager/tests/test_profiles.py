"""Run in the server environment. Uses only transient loopback ports and generated frames."""
import asyncio
import os
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

import aiohttp
import numpy as np
import cv2
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from teleimager.configuration import PROFILES, load_config, resolve_config, validate_config
from teleimager.healthcheck import check
from teleimager.image_client import ImageClient, ZMQ_PublisherThread
from teleimager import image_server as server


def config(profile):
    return load_config(PROFILES[profile.lower().replace("-", "")])


def ports(count):
    sockets = []
    try:
        for _ in range(count):
            sock = socket.socket()
            sockets.append(sock)
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_grid_preserves_clock_and_original_frame(self):
        source = server.BGRArrayVideoStreamTrack()
        source.push_frame(np.zeros((1080, 1920, 3), np.uint8))
        original = await source.recv()
        source._queue.put_nowait(original)
        track = server.GridPreviewTrack(source)
        preview = await asyncio.wait_for(track.recv(), 1)
        self.assertEqual((preview.width, preview.height), (640, 360))
        self.assertEqual((preview.pts, preview.time_base), (original.pts, original.time_base))
        self.assertEqual((original.width, original.height), (1920, 1080))
        source.push_frame(np.zeros((120, 160, 3), np.uint8))
        source.push_frame(np.zeros((240, 320, 3), np.uint8))
        small = await asyncio.wait_for(track.recv(), 1)
        self.assertEqual((small.width, small.height), (320, 240))
        track.stop()
        self.assertEqual(source.readyState, "ended")


class ProfileTests(unittest.TestCase):
    def test_layout_and_serial_numbers(self):
        self.assertEqual(config("g1")["head_camera"]["image_shape"], [480, 1280])
        self.assertTrue(config("G1")["head_camera"]["binocular"])
        g1d = config("G1-D")
        self.assertEqual([g1d[t]["serial_number"] for t in
                          ("head_camera", "left_wrist_camera", "right_wrist_camera")],
                         ["153222071408", "0001", "0002"])
        self.assertEqual(g1d["left_wrist_camera"]["webrtc_port"], 60002)
        self.assertEqual(config("h2")["torso_camera"]["webrtc_port"], 60002)
        self.assertEqual(config("h2")["head_rgbd_camera"]["zmq_port"], 55560)

    def test_explicit_profile_beats_environment(self):
        with patch.dict(os.environ, TELEIMAGER_CONFIG="/unused", TELEIMAGER_PROFILE="g1"):
            self.assertEqual(resolve_config("g1d").name, "g1d.yaml")
            self.assertEqual(str(resolve_config()), "/unused")

    def test_bad_config_fails_before_open(self):
        for key, value in (("fps", 0), ("image_shape", [1]), ("serial_number", None),
                           ("zmq_port", 60002), ("enable_zmq", "false"), ("webrtc_port", 60000)):
            cfg = config("g1d")
            cfg["head_camera"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_config(cfg)

    def test_bitrate_and_gop(self):
        server._apply_webrtc_config(config("g1d")["webrtc"])
        self.addCleanup(server._apply_webrtc_config, {})
        self.assertEqual(server.h264.DEFAULT_BITRATE, 5000000)
        self.assertEqual(server.vpx.MAX_BITRATE, 8000000)
        server._apply_webrtc_config({"gop_length": 32})
        self.assertEqual(server._GOP_LENGTH, 32)

    def test_firefox_mdns(self):
        params = {"sdp": "a=foo.local\r\na=end-of-candidates\r\n"}
        self.assertNotIn("end-of-candidates", server._browser_offer(params, "Firefox/143")["sdp"])
        self.assertEqual(server._browser_offer(params, "Chrome"), params)

    def test_latest_slot_preserves_whole_rgbd(self):
        sender = ZMQ_PublisherThread(1)
        sender.send(b"old")
        sender.send((b"meta", b"rgb", b"depth"))
        self.assertEqual(sender._queue.get_nowait(), (b"meta", b"rgb", b"depth"))
        with self.assertRaises(ValueError):
            ZMQ_PublisherThread(1, conflate=True).send((b"m", b"r", b"d"))

    def test_uvc_resolves_serial_after_renumber(self):
        import uvc
        with patch.object(uvc, "device_list", return_value=[{"uid": "5:11", "serialNumber": "01.00.00"}]):
            self.assertEqual(server.ImageServer._uvc_uid(config("g1")["head_camera"]), "5:11")


class FakeSensor(server.BaseCamera):
    def __init__(self, name, cfg):
        super().__init__(name, cfg["image_shape"], 30, True, cfg.get("zmq_port"),
                         cfg.get("enable_webrtc"), cfg.get("webrtc_port"))
        h, w = self._img_shape
        self.image = np.zeros((h, w, 3), np.uint8)
        self.depth = np.ones((h, w), np.uint16).tobytes()
        self.raw = self.depth if cfg["type"] == "opencv_depth" else cv2.imencode(".jpg", self.image)[1].tobytes()
        self.released = False

    def _update_frame(self):
        self._zmq_buffer.write(self.raw)
        if self._webrtc_buffer:
            self._webrtc_buffer.write(self.image)
        self._ready.set()

    def get_depth_frame(self):
        return self.depth

    def release(self):
        self.released = True


async def decode(port, codec):
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    try:
        video = pc.addTransceiver("video", direction="recvonly")
        await pc.setLocalDescription(await pc.createOffer())
        offer = pc.localDescription
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=14)) as client:
            async with client.post(f"http://127.0.0.1:{port}/offer",
                                   json=dict(sdp=offer.sdp, type=offer.type, codec=codec)) as response:
                response.raise_for_status()
                answer = await response.json()
        await pc.setRemoteDescription(RTCSessionDescription(**answer))
        frame = await asyncio.wait_for(video.receiver.track.recv(), 6)
        return frame.width, frame.height, codec.lower() + "/90000" in answer["sdp"].lower()
    finally:
        await pc.close()


class LoopbackTests(unittest.TestCase):
    def boot(self, cfg, factory=FakeSensor):
        unused = ports(16)
        env = patch.dict(os.environ, TELEIMAGER_CONFIG_HOST="127.0.0.1", TELEIMAGER_CONFIG_PORT=str(unused.pop()),
                         TELEIMAGER_ZMQ_HOST="127.0.0.1", TELEIMAGER_WEBRTC_HOST="127.0.0.1",
                         TELEIMAGER_ZMQ_ALLOW="127.0.0.1/32", XR_TELEOP_WEBRTC_SCHEME="http")
        env.start()
        self.addCleanup(env.stop)
        scheme = patch.object(server, "WEBRTC_SCHEME", "http")
        scheme.start()
        self.addCleanup(scheme.stop)
        for name, cam in cfg.items():
            if name == "webrtc":
                continue
            if cam.get("zmq_port"):
                cam["zmq_port"] = unused.pop()
            if cam.get("webrtc_port"):
                cam["webrtc_port"] = unused.pop()
            if "image_shape" in cam:
                cam["image_shape"] = [48, 64]
            if "depth" in cam:
                cam["depth"]["image_shape"] = [48, 64]
        srv = server.ImageServer(cfg)
        srv._open_camera = factory
        self.addCleanup(srv.wait)
        self.addCleanup(srv.stop)
        srv.start()
        return srv

    def test_g1_webrtc_and_zmq(self):
        cfg = config("g1")
        self.boot(cfg)
        check(cfg, 6)
        port = cfg["head_camera"]["webrtc_port"]
        for codec in ("h264", "vp8"):
            self.assertEqual(asyncio.run(decode(port, codec)), (64, 48, True))

    def test_h2_inline_depth_and_four_cameras(self):
        cfg = config("h2")
        srv = self.boot(cfg)
        check(cfg, 7)
        self.assertTrue(srv._zmq_publisher_manager._publisher_threads[
            ("127.0.0.1", cfg["head_camera"]["zmq_port"])]._conflate)
        self.assertFalse(srv._zmq_publisher_manager._publisher_threads[
            ("127.0.0.1", cfg["head_rgbd_camera"]["zmq_port"])]._conflate)

    def test_independent_clients_and_rgbd_decode(self):
        cfg = config("h2")
        self.boot(cfg)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, XDG_CACHE_HOME=tmp):
            def connect():
                return ImageClient("127.0.0.1", int(os.environ["TELEIMAGER_CONFIG_PORT"]), request_bgr=True)

            first, second = connect(), connect()
            self.addCleanup(second.close)
            first.close()
            end = time.monotonic() + 4
            while time.monotonic() < end:
                frame = second.get_head_rgbd_frame()
                if frame.depth is not None and second.get_torso_frame().bgr is not None:
                    break
                time.sleep(0.05)
            self.assertEqual(frame.depth.shape, (48, 64))
            self.assertEqual(frame.bgr.shape, (48, 64, 3))
            self.assertEqual(second.get_torso_frame().bgr.shape, (48, 64, 3))

    def test_g1d_reconnect_and_aligned_depth(self):
        cfg = config("g1d")
        cfg["head_camera"]["enable_depth"] = True
        cfg["head_rgbd_camera"] = dict(type="rgbd", data_format="rgbd", enable_zmq=True,
                                      zmq_port=55560, color_camera="head_camera", depth_camera="head_camera")
        opened = []

        def factory(name, cam):
            opened.append(name)
            if name == "left_wrist_camera" and opened.count(name) == 1:
                raise OSError("simulated unplug")
            return FakeSensor(name, cam)

        self.boot(cfg, factory)
        check(cfg, 7)
        self.assertEqual(opened.count("left_wrist_camera"), 2)
        self.assertEqual(opened.count("head_camera"), 1)
        self.assertEqual(opened.count("right_wrist_camera"), 1)


if __name__ == "__main__":
    unittest.main()
