"""H2 scene tests use only synthetic data, loopback and stub camera services."""
import io
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from teleop_web import scene
from teleop_web.server import AppHandler


def rgb(**changes):
    return dict(dict(type="opencv", image_shape=[1080, 1920], fps=30,
                     enable_zmq=True, zmq_port=55555, enable_webrtc=True, webrtc_port=60001),
                **changes)


class CameraTests(unittest.TestCase):
    def test_configured_colors_only_and_linked_depth(self):
        cfg = {
            "head_camera": rgb(serial_number="usb-head"),
            "head_rgbd_camera": dict(type="rgbd", enable_zmq=True, zmq_port=55560),
            "left_wrist_camera": rgb(fps=15, enable_webrtc=False, zmq_port=55557),
            "right_wrist_camera": rgb(enable_zmq=False, enable_webrtc=False),
            "head_depth_camera": dict(type="opencv_depth", enable_zmq=True, zmq_port=55561),
            "webrtc": {"bitrate": {}},
        }
        cameras = list(scene.sources(cfg, {"usb-head": "Test camera"}))
        self.assertEqual([c["name"] for c in cameras], ["head_camera", "left_wrist_camera"])
        self.assertTrue(cameras[0]["depth"])
        self.assertEqual(cameras[0]["model"], "Test camera")
        self.assertEqual(cameras[1]["fps"], 15)
        self.assertIsNone(cameras[1]["webrtc_port"])

    def test_one_or_four_cameras_and_invalid_ports(self):
        cfg = {name: rgb(webrtc_port=60001 + i, zmq_port=55555 + i) for i, name in enumerate(scene.ROLES)}
        self.assertEqual(len(list(scene.sources(cfg, {}))), 4)
        cfg = {"head_camera": rgb(enable_zmq=False), "../etc": rgb(),
               "invalid": rgb(webrtc_port=70000, zmq_port=-1)}
        self.assertEqual([c["name"] for c in scene.sources(cfg, {})], ["head_camera"])

    @patch("teleop_web.scene._usb_models", return_value={})
    @patch("teleop_web.scene._config")
    def test_refresh_invalidates_earlier_ports(self, config, _models):
        client = scene.Scene("https")
        config.side_effect = [{"head_camera": rgb()}, {}]
        with patch.object(client, "_request", return_value={"ready": True}):
            self.assertTrue(client.inventory()[0]["webrtc_ready"])
            self.assertEqual(client.stream_port("head_camera", "webrtc"), 60001)
            self.assertEqual(client.inventory(refresh=True), [])
            with self.assertRaises(scene.SceneUnavailable):
                client.stream_port("head_camera", "webrtc")

    @patch("teleop_web.scene.subscriber")
    def test_fallback_probes_jpeg_when_webrtc_is_down(self, subscriber):
        client = scene.Scene("https")
        camera = next(scene.sources({"head_camera": rgb()}, {}))
        sub = subscriber.return_value.__enter__.return_value
        sub.recv.side_effect = [b"\xff\xd8test\xff\xd9", b"not a JPEG"]
        with patch.object(client, "_request", side_effect=scene.SceneUnavailable()):
            first = client._probe(camera)
            self.assertTrue(first["online"])
            self.assertFalse(first["webrtc_ready"])
            self.assertFalse(client._probe(camera)["online"])

    def test_preview_reduces_only_large_jpegs(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("requires the teleop OpenCV environment")
        for w, h in [(1920, 1080), (1280, 960), (320, 240)]:
            with self.subTest(width=w):
                frame = cv2.imencode(".jpg", np.zeros((h, w, 3), np.uint8))[1].tobytes()
                scaled = scene.preview_jpeg(frame)
                if w <= 640:
                    self.assertEqual(scaled, frame)
                else:
                    self.assertLess(len(scaled), len(frame))
                    image = cv2.imdecode(np.frombuffer(scaled, np.uint8), cv2.IMREAD_COLOR)
                    self.assertEqual(image.shape[:2], (round(h * 640 / w), 640))

    @patch("teleop_web.scene.subscriber")
    def test_mjpeg_stops_when_frames_stop(self, subscriber):
        client = scene.Scene("https")
        handler = MagicMock(wfile=io.BytesIO())
        sub = subscriber.return_value.__enter__.return_value
        sub.poll.side_effect = [True, False]
        sub.recv.return_value = b"\xff\xd8test\xff\xd9"
        with patch.object(client, "stream_port", return_value=55555):
            client.mjpeg("head_camera", handler)
        handler.send_response.assert_called_once_with(200)
        self.assertIn(b"Content-Length: 8\r\n\r\n\xff\xd8test\xff\xd9", handler.wfile.getvalue())
        subscriber.return_value.__exit__.assert_called_once()


class SceneHttpTests(unittest.TestCase):
    def setUp(self):
        self.client = scene.Scene("http")
        manager = SimpleNamespace(scene=self.client, logger=MagicMock())
        handler = type("TestSceneHandler", (AppHandler,), {"manager": manager})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = "http://127.0.0.1:" + str(httpd.server_port)
        self.open = build_opener(ProxyHandler({})).open
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(httpd.shutdown)

    def test_inventory_error_and_assets_without_a_teleop_task(self):
        with patch.object(self.client, "inventory", side_effect=scene.SceneUnavailable("offline")):
            with self.assertRaises(HTTPError) as raised:
                self.open(self.base + "/api/scene/cameras", timeout=3)
            self.assertEqual(raised.exception.code, 503)
        for url in ("/scene.js", "/live-video.js", "/h2.css"):
            with self.open(self.base + url, timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(response.read())

    def test_offer_uses_configured_camera_only(self):
        def post(name, **payload):
            url = self.base + "/api/scene/" + name + "/webrtc/offer"
            req = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
            with self.open(req, timeout=3) as response:
                return json.load(response)

        rows = list(scene.sources({"head_camera": rgb()}, {}))
        answer = {"type": "answer", "sdp": "v=0\r\n..."}
        with patch.object(self.client, "inventory", return_value=rows), \
                patch.object(self.client, "_request", return_value=answer) as proxy:
            self.assertEqual(post("head_camera", type="offer", sdp="v=0\r\n...", port=12345), answer)
            self.assertEqual(proxy.call_args.args[:2], (60001, "/offer"))
            self.assertNotIn("port", proxy.call_args.args[2])
            self.assertEqual(proxy.call_args.args[2]["preview"], "single")
            self.assertEqual(post("head_camera", type="offer", sdp="v=0", preview="grid"), answer)
            self.assertEqual(proxy.call_args.args[2]["preview"], "grid")
            proxy.reset_mock()
            for name, kind, code in (("other", "offer", 502), ("head_camera", "answer", 400)):
                with self.assertRaises(HTTPError) as raised:
                    post(name, type=kind, sdp="v=0")
                self.assertEqual(raised.exception.code, code)
            proxy.assert_not_called()
