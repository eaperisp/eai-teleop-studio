import json
import math
import socket
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from teleop_web.motor_telemetry import MotorTelemetry
from teleop_web.server import AppHandler, DamiaoMotorDebug


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        self.t = MotorTelemetry()
        self.t.config = dict(can_device="can0", can_id=1, pmax=12.5, vmax=8.0, tmax=40.0)
        self.t.connected = True
        self.t.registers = dict(master_id=17, pmax=12.5, vmax=8.0, tmax=40.0)

    def record(self, now, v=2):
        self.t.record(0, v, 3, 1, 25, 26, now, 1000 + now)

    def test_velocity_integration_and_reverse_travel(self):
        self.record(0)
        self.record(0.25)
        self.record(0.5)
        self.assertAlmostEqual(self.t.latest["accumulated_angle_rad"], 1)
        self.record(0.75, -2)
        self.record(1, -2)
        self.assertAlmostEqual(self.t.latest["accumulated_angle_rad"], 0.5)
        self.assertAlmostEqual(self.t.latest["travel_angle_rad"], 2)
        self.assertAlmostEqual(self.t.latest["accumulated_turns"], 0.5 / math.tau)

    def test_gap_does_not_invent_angle_and_stays_incomplete(self):
        self.record(1)
        self.record(1.1)
        before = self.t.latest["accumulated_angle_rad"]
        self.record(5)
        self.assertEqual(self.t.latest["accumulated_angle_rad"], before)
        self.assertFalse(self.t.latest["angle_valid"])
        self.record(5.1)
        self.assertFalse(self.t.latest["angle_valid"])
        self.assertEqual(self.t.latest["segment"], 1)

    def test_zero_quantization_does_not_accumulate_rotation(self):
        self.record(0, 8 / 4095)
        self.record(0.25, 8 / 4095)
        self.assertEqual(self.t.latest["accumulated_angle_rad"], 0)
        self.assertNotEqual(self.t.latest["velocity_rad_s"], 0)

    def test_stale_and_disconnected_are_not_zero(self):
        self.record(1)
        state = self.t.snapshot(now=2)
        self.assertFalse(state["valid"])
        self.assertEqual(state["status"], "stale")
        self.assertFalse(state["latest"]["angle_valid"])
        self.assertEqual(state["latest"]["velocity_rad_s"], 2)
        self.t.connected = False
        self.assertEqual(self.t.snapshot(now=1.1)["status"], "offline")

    def test_reset_new_stream_zeroes_software_only(self):
        self.record(1)
        old = self.t.stream_id
        self.t._socket = MagicMock()
        self.t.reset()
        self.assertNotEqual(old, self.t.stream_id)
        self.assertIsNone(self.t.latest)
        self.t._socket.send.assert_not_called()
        self.record(2)
        self.assertEqual(self.t.latest["accumulated_angle_rad"], 0)

    def test_cursor_pagination_and_truncated_history(self):
        from collections import deque
        self.t.samples = deque(maxlen=2)
        for i in range(4):
            self.record(i * 0.1)
        first = self.t.snapshot(0, 1, now=0.4)
        self.assertTrue(first["history_lost"])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_sequence"], 3)
        second = self.t.snapshot(3, 1, now=0.4)
        self.assertEqual(second["samples"][0]["sequence"], 4)
        self.assertFalse(second["has_more"])
        self.assertEqual(self.t.snapshot(4, 600)["samples"], [])

    def test_reject_wrong_master_flags_and_parameter_responses(self):
        frame = bytes.fromhex("11 80 00 80 08 00 19 1a")
        for can_id, dlc in [(18, 8), (17 | 0x80000000, 8), (17 | 0x20000000, 8), (0x7ff, 8), (17, 6)]:
            self.t.receive(struct.pack(self.t.FRAME, can_id, dlc, frame), now=1)
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, bytes.fromhex("01 00 33 07 11 00 00 00")), now=1)
        self.assertIsNone(self.t.latest)
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, frame), now=1)
        self.assertEqual(self.t.latest["state_code"], 1)
        self.assertEqual(self.t.latest["motor_temp_c"], 26)

    def test_master_id_discovery_uses_full_target_id(self):
        self.t.config["can_id"] = 257
        self.t.registers = {}
        self.t._pending = {7: 1}
        wrong = bytes.fromhex("01 00 33 07 11 00 00 00")
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, wrong), now=1.1)
        self.assertEqual(self.t.registers, {})
        correct = bytes.fromhex("01 01 33 07 11 00 00 00")
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, correct), now=1.1)
        self.assertEqual(self.t.registers, {"master_id": 17})

    def test_device_ranges_used_and_mismatch_reported(self):
        self.t._pending = {22: 1}
        raw = bytes([1, 0, 0x33, 22]) + struct.pack("<f", 10)
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, raw), now=1.1)
        frame = bytes.fromhex("11 80 00 ff f8 00 19 1a")
        self.t.receive(struct.pack(self.t.FRAME, 17, 8, frame), now=1.2)
        self.assertAlmostEqual(self.t.latest["velocity_rad_s"], 10)
        self.assertIn("vmax", self.t.snapshot(now=1.2)["range_mismatch"])

    def test_receiver_ignores_local_frames_and_only_sends_queries(self):
        fake = MagicMock()
        stop = threading.Event()
        flags = getattr(socket, "MSG_DONTROUTE", 4)
        def receive(_):
            stop.set()
            return b"x" * 16, [], flags, None
        fake.recvmsg.side_effect = receive
        with patch.object(socket, "MSG_DONTROUTE", flags, create=True), patch.object(self.t, "receive") as consume:
            self.t._run(fake, stop)
        consume.assert_not_called()
        for call in fake.send.call_args_list:
            can_id, dlc, payload = struct.unpack(self.t.FRAME, call.args[0])
            self.assertEqual(can_id, 0x7ff)
            self.assertIn(payload[2], (0x33, 0xcc))
        fake.close.assert_called_once()

    def test_control_decoder_skips_telemetry_register_reply(self):
        with tempfile.TemporaryDirectory() as directory:
            motor = DamiaoMotorDebug(Path(directory) / "motor.json")
            motor._socket = MagicMock()
            motor.telemetry.registers["master_id"] = 17
            motor._feedback_after_ns = 1
            timestamp = [(socket.SOL_SOCKET, getattr(socket, "SO_TIMESTAMPNS", 35), struct.pack("@ll", 0, 2))]
            motor._socket.recvmsg.side_effect = [
                (struct.pack(self.t.FRAME, 17, 8, bytes.fromhex(payload)), timestamp, 0, None)
                for payload in ("01 00 33 07 11 00 00 00", "11 80 00 80 08 00 19 1a")
            ]
            self.assertTrue(motor._read_feedback(motor.config))
            self.assertEqual(motor.last_feedback["state_code"], 1)


class ApiTests(unittest.TestCase):
    def test_http_contract_and_reset(self):
        telemetry = MotorTelemetry()
        handler = type("TestHandler", (AppHandler,), {})
        handler.manager = SimpleNamespace(motor_debug=SimpleNamespace(telemetry=telemetry), logger=MagicMock())
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for asset in ("motor-telemetry.js", "motor-telemetry.css"):
                with urllib.request.urlopen(base + "/" + asset) as response:
                    self.assertEqual(response.status, 200)
            with urllib.request.urlopen(base + "/api/motor/telemetry?limit=0") as response:
                old = json.load(response)
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertEqual(old["status"], "offline")
            for query in ("limit=2001", "after=-1", "after=wat"):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(base + "/api/motor/telemetry?" + query)
                self.assertEqual(error.exception.code, 400)
            request = urllib.request.Request(base + "/api/motor/telemetry/reset", data=b"{}", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request) as response:
                self.assertNotEqual(json.load(response)["stream_id"], old["stream_id"])
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
