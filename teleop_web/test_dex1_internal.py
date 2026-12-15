"""G1-D internal wiring. No physical DDS participant or hardware required."""
from types import SimpleNamespace as Obj
import unittest

from teleop.robot_control.dex1 import Dex1
from teleop.robot_control.dex1_internal import InternalDex1, ACTIVE, BUSY, NO_DATA
from teleop_web.dex1 import Console


class Bus:
    def __init__(self):
        self.packets = []
        self.busy = False
        self.msg = Obj(tick=500, mode_machine=5, mode_pr=0,
                       sample_info=Obj(publication_handle=12),
                       motor_state=[Obj(mode=0, q=0., vol=0., motorstate=0) for _ in range(35)])
        for i in (31, 33):
            self.msg.motor_state[i].vol = 46.5

    def begin(self):
        self.started = True

    def end(self):
        self.started = False

    def external_command(self):
        return self.busy

    def latest(self):
        return self.msg

    def new_message(self):
        return Obj(motor_cmd=[Obj(mode=0, kp=0., kd=0., tau=0., q=0., dq=0.) for _ in range(35)])

    def write(self, packet):
        assert self.started
        self.packets.append(packet)


class InternalTests(unittest.TestCase):
    def setUp(self):
        self.now = 5.
        self.bus = Bus()
        clock = lambda: self.now
        self.io = InternalDex1(self.bus, clock)
        self.d = Dex1(io=self.io, simulation=True, clock=clock)
        self.c = Console(self.d, "test-only", clock)
        self.addCleanup(self.d.close)
        self.now += 1.1
        self.io.poll()
        self.claim = dict(op="claim", side="both", mode="manual", key="test-only", confirm_internal=True)

    def sample(self):
        self.now += .03
        self.bus.msg.tick += 30
        self.io.poll()
        self.c.check()

    def drive(self, **targets):
        self.c.handle(1, dict(op="manual", targets=targets))

    def test_joint_mapping_and_only_one_packet(self):
        self.bus.msg.motor_state[31].q = 1.
        self.bus.msg.motor_state[33].q = 2.
        self.sample()
        s = self.c.status(1)
        self.assertEqual(s["feedback"]["left"]["q"], 1.)
        self.assertEqual(s["feedback"]["right"]["q"], 2.)
        with self.assertRaises(ValueError):
            self.c.handle(1, dict(self.claim, confirm_internal=False))
        self.c.handle(1, self.claim)
        self.assertFalse(self.bus.packets)
        self.drive(left=1., right=0.)
        self.assertEqual(len(self.bus.packets), 1)
        p = self.bus.packets[0]
        self.assertEqual((p.mode_machine, p.mode_pr), (5, 0))
        self.assertGreater(p.motor_cmd[31].q, 1.)
        self.assertLess(p.motor_cmd[33].q, 2.)
        self.assertEqual([i for i, m in enumerate(p.motor_cmd) if any(vars(m).values())], [31,33])
        self.sample()
        self.drive(right=.5)
        self.assertEqual([i for i,m in enumerate(self.bus.packets[-1].motor_cmd) if any(vars(m).values())], [33])
        self.c.handle(1, dict(op="stop"))
        self.c.handle(1, dict(op="release"))
        self.assertEqual(len(self.bus.packets), 2)

    def test_online_requires_voltage_and_healthy_motor(self):
        self.bus.msg.motor_state[31].vol = 0
        self.bus.msg.motor_state[33].motorstate = 8
        self.sample()
        self.assertFalse(any(s["online"] for s in self.d.snapshot().values()))
        with self.assertRaises(ValueError):
            self.c.handle(1, self.claim)

    def test_other_commands_revoke(self):
        self.c.handle(1, self.claim)
        self.bus.busy = True
        with self.assertRaises(ValueError):
            self.drive(left=1.)
        self.assertEqual(self.io.blocked, BUSY)
        self.assertIsNone(self.c.owner)
        self.assertFalse(self.bus.packets)

    def test_machine_and_arm_modes(self):
        self.bus.msg.motor_state[17].mode = 1
        self.sample()
        self.assertEqual(self.io.blocked, ACTIVE)
        with self.assertRaises(ValueError):
            self.c.handle(1, self.claim)
        self.bus.msg.mode_machine = 0
        self.sample()
        self.assertFalse(self.d.snapshot()["left"]["online"])

    def test_replayed_tick_does_not_keep_online(self):
        self.c.handle(1, self.claim)
        self.now += .21
        self.io.poll()
        self.c.check()
        self.assertEqual(self.io.blocked, NO_DATA)
        self.assertFalse(self.d.owned)
        self.assertFalse(self.bus.packets)

    def test_unselected_motor(self):
        self.c.handle(1, dict(self.claim,side="left"))
        with self.assertRaises(ValueError):
            self.io.send_batch({"right": 1.})
        self.assertFalse(self.bus.packets)
