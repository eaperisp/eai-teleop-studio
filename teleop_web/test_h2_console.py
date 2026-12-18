"""Check the installed H2 console with a loopback HTTP server and no hardware."""
import gzip
from http.client import HTTPConnection
from http.server import HTTPServer
import json
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from teleop_web.server import AppHandler, DEFAULT_HAND_WEB_CONFIG_FILE, HandDebugService


class H2ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.process = None
        self.manager.hand_debug = HandDebugService(DEFAULT_HAND_WEB_CONFIG_FILE, self.manager.logger)
        self.addCleanup(self.manager.hand_debug.close)

        class Handler(AppHandler):
            manager = self.manager

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, args=(.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.address = server.server_address

    def request(self, path, payload=None, expected=200):
        conn = HTTPConnection(*self.address, timeout=3)
        try:
            headers = {"Accept-Encoding": "gzip", "Content-Type": "application/json"}
            if payload is None:
                conn.request("GET", path, headers=headers)
            else:
                conn.request("POST", path, json.dumps(payload), headers)
            response = conn.getresponse()
            self.assertEqual(response.status, expected, path)
            body = response.read()
            return gzip.decompress(body) if response.getheader("Content-Encoding") == "gzip" else body
        finally:
            conn.close()

    def test_pages_and_assets_are_served(self):
        page = self.request("/")
        for view in (b"handDebug", b"inspection", b"lidar"):
            self.assertIn(b'data-view="' + view + b'"', page)
            self.assertIn(b'id="' + view + b'View"', page)
        for path in ("/app.js", "/inspection.js", "/inspection.css", "/lidar.js"):
            self.assertIn(path.encode(), page)
            self.assertTrue(self.request(path))
        for side in ("left", "right"):
            self.assertIn(b"<robot", self.request(f"/assets/brainco_hand/brainco_{side}.urdf"))

    def test_pair_and_feedback_without_opening_ports(self):
        with patch("teleop_web.server.urllib.request.urlopen", side_effect=OSError):
            state = self.manager.hand_debug.state()
        revo = next(d for d in state["devices"] if d["id"] == "brainco_revo2")
        self.assertEqual(state["defaults"][revo["id"]]["default_transport"], "h2_pair")
        self.assertIn("h2_pair", [t["id"] for t in revo["transports"]])
        self.assertFalse(json.loads(self.request("/api/hand/feedback"))["connected"])

    def test_inspection_routes(self):
        for device in ("acoustic", "gimbal"):
            self.manager.inspection.request.return_value = {"device": device, "jpeg": "x" * 3000}
            self.assertEqual(json.loads(self.request("/api/inspection/" + device))["device"], device)
            self.manager.inspection.request.assert_called_with(device)
        self.manager.lidar.snapshot.return_value = {"live": False}
        self.assertFalse(json.loads(self.request("/api/inspection/lidar"))["live"])

    def test_teleop_blocks_manual_commands(self):
        self.manager.process = Mock()
        self.manager.process.poll.return_value = None
        self.manager.hand_debug = Mock()
        self.manager.hand_debug.state.return_value = {}
        self.request("/api/hand/command", {}, expected=400)
        self.request("/api/inspection/gimbal", {"action": "aim"}, expected=400)
        self.manager.hand_debug.command.assert_not_called()
        self.manager.inspection.request.assert_not_called()
