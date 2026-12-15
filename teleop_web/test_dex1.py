"""Offline tests only. No SDK imports or hardware publishers."""
import asyncio
from pathlib import Path
import sys
import unittest

from aiohttp.test_utils import TestClient, TestServer

from teleop.robot_control.dex1 import Dex1, SIDES, TRAVEL, xr_opening
from teleop_web.dex1 import Console, make_app
from teleop_web.server import build_command, validate_device, validate_task, ValidationError


class FakeIO:
    def __init__(self):
        self.callbacks, self.commands = {}, []

    def listen(self, side, callback):
        self.callbacks[side] = callback

    def report(self, q=2.7):
        for side, callback in self.callbacks.items():
            callback(side, q)

    def prepare(self, sides):
        self.prepared = tuple(sides)

    def send_batch(self, targets):
        for side, q in targets.items():
            assert side in self.prepared
            self.commands.append((side, q))

    def release(self):
        self.prepared = ()

    def close(self):
        self.callbacks.clear()


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.t = 10.
        self.io = FakeIO()
        self.d = Dex1(io=self.io, simulation=True, clock=lambda: self.t)
        self.addCleanup(self.d.close)
        self.console = Console(self.d, "pair", lambda: self.t)
        self.claim = dict(op="claim", key="pair", side="both", mode="manual")

    def test_input_mapping(self):
        self.assertIsNone(xr_opening("controller", {"triggerValue": 1}))
        for trigger in [0, .4, 1]:
            self.assertEqual(xr_opening("controller", dict(triggerValue=trigger, squeeze=True)), 1-trigger)
        for cm, fraction in ((4, 0), (6, .5), (9, 1)):
            self.assertAlmostEqual(xr_opening("hand", {"pinchValue": cm / 100}), fraction)
        self.assertIsNone(xr_opening("hand", {}))

    def test_controller_command_and_single_side(self):
        task = validate_task(dict(name="grip", instruction="Grip the object", description="夹取"))
        for mode in ("controller", "hand"):
            device = validate_device(dict(ee="dex1", input_mode=mode, network_interface="eth0"))
            cmd = build_command(device, task, Path("/tmp/data"))
            self.assertIn("--ee=dex1", cmd)
            self.assertIn("--input-mode="+mode, cmd)
            self.assertIn("--network-interface=eth0", cmd)
            device = validate_device(dict(left_ee="none", right_ee="dex1", input_mode=mode))
            self.assertIn("--right-ee=dex1", build_command(device, task, Path("/tmp/data")))
        with self.assertRaises(ValidationError):
            validate_device(dict(ee="dex1", input_mode="controller", motor_button_control=True))

    def test_offline_cannot_take_or_wait_forever(self):
        with self.assertRaises(RuntimeError):
            self.d.wait_ready(0)
        with self.assertRaises(ValueError):
            self.console.handle("alice", self.claim)
        self.io.report()
        with self.assertRaises(ValueError):
            self.console.handle("alice", dict(self.claim, key="invalid"))
        self.assertFalse(self.d.owned)
        self.assertEqual(self.io.commands, [])

    def test_separate_input_clocks_and_record(self):
        self.io.report()
        self.d.acquire()
        samples = dict(left=(self.t, 1, 1), right=(self.t-.3, 0, 1))
        state = self.d.xr_step(samples, "controller", True)
        self.assertEqual(len(self.io.commands), 1)
        self.assertEqual(self.io.commands[0][0], "left")
        self.assertLess(self.io.commands[0][1], 2.7)
        self.assertEqual(self.d.record(state, "left"), ([2.7], [self.io.commands[0][1]]))
        self.assertEqual(self.d.record({}, "right"), ([], []))
        self.d.xr_step(samples, "controller", False)
        self.assertEqual(len(self.io.commands), 1)

    def test_limits_and_malformed(self):
        self.io.report()
        self.d.acquire()
        for bad in [True, None, float("nan"), float("inf"), 1.1, -1, "1"]:
            with self.assertRaises(ValueError):
                self.d.step(dict(left=.5, right=bad))
        self.assertEqual(self.io.commands, [])
        for _ in range(10):
            self.t += .03
            self.io.report()
            self.d.step(dict(left=1., right=0.))
        self.assertEqual(len(self.io.commands),20)
        for side, q in self.io.commands:
            self.assertLessEqual(abs(q-2.7), .18001)
            self.assertTrue(0 <= q <= TRAVEL)

    def test_takeover_and_expiry(self):
        self.io.report()
        self.console.handle("alice", self.claim)
        with self.assertRaises(ValueError):
            self.console.handle("bob", self.claim)
        with self.assertRaises(ValueError):
            self.console.handle("bob", dict(op="release"))
        self.assertEqual(self.io.commands, [])
        self.console.handle("alice", dict(op="manual",targets={"left":0}))
        self.t += .21
        self.io.report()
        self.console.check()
        self.assertFalse(self.d.owned)
        self.assertEqual(len(self.io.commands),1)

    def test_only_enabled_side_and_loss(self):
        self.io.callbacks["right"]("right", 2.)
        self.console.handle("alice", dict(self.claim,side="right",mode="xr"))
        for op, side in (("manual","right"), ("xr","left")):
            with self.assertRaises(ValueError):
                self.console.handle("alice",dict(op=op,targets={side:.8}))
        self.console.handle("alice",dict(op="xr",targets={"right":.8}))
        self.console.handle("alice", dict(op="stop"))
        self.io.report(float("nan"))
        self.console.check()
        self.assertFalse(self.d.owned)
        self.assertEqual([s for s,q in self.io.commands],["right"])

    @unittest.skipUnless(sys.platform == "linux", "Linux DDS process lock")
    def test_mutual_exclusion(self):
        a,b = Dex1(io=FakeIO()), Dex1(io=FakeIO())
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.acquire()
        with self.assertRaises(RuntimeError):
            b.acquire()
        a.release()
        b.acquire()


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.io = FakeIO()
        self.d = Dex1(io=self.io, simulation=True)
        self.c = Console(self.d,"123")
        self.client = TestClient(TestServer(make_app(self.c)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.origin = str(self.client.make_url("/")).rstrip("/")

    async def test_control_socket(self):
        r = await self.client.get("/")
        self.assertEqual(r.status,200)
        r = await self.client.get("/ws",headers={"Origin":"https://invalid.example"})
        self.assertEqual(r.status,403)
        ws = await self.client.ws_connect("/ws",origin=self.origin)
        self.assertFalse((await ws.receive_json())["mine"])
        self.io.report()
        await ws.send_json(dict(op="claim",mode="manual",key="123",side="both"))
        for _ in range(12):
            await asyncio.sleep(.02)
            self.io.report()
        p = await ws.receive_json()
        self.assertTrue(p["mine"])
        msg = dict(op="manual",nonce=p["nonce"],targets={"right":1})
        await ws.send_json(msg)
        await ws.send_json(msg)
        await asyncio.sleep(.05)
        self.assertFalse(self.d.owned)
        self.assertEqual(len(self.io.commands),1)
        await ws.close()


if __name__ == "__main__":
    unittest.main()
