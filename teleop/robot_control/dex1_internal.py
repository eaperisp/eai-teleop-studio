"""G1-D onboard Dex1-1. Only for the dedicated gripper console.

An application that already drives the arms must place both gripper slots in
its own LowCmd, never start a second independent whole-body writer.
"""
from __future__ import annotations

import time

from teleop.robot_control.dex1 import MAX_AGE, TRAVEL

MOTORS = {"left": 31, "right": 33}
BUSY = "检测到其他整机控制指令，请先结束其他控制任务"
ACTIVE = "非夹爪关节已使能，不能单独接管夹爪"
NO_DATA = "等待本体 rt/lowstate 反馈"


class OnboardDDS:
    """Keep only the latest state. Use one participant to exclude our own writes."""

    def __init__(self, domain=0):
        from cyclonedds.domain import DomainParticipant
        from cyclonedds.qos import Policy, Qos
        from cyclonedds.sub import DataReader
        from cyclonedds.topic import Topic
        from unitree_sdk2py.idl.unitree_hg.msg.dds_ import LowCmd_, LowState_
        from unitree_sdk2py.utils.crc import CRC

        self.participant = DomainParticipant(domain)
        self.crc = CRC()
        qos = Qos(Policy.Reliability.BestEffort, Policy.History.KeepLast(1),
                  Policy.IgnoreLocal.Participant)
        self.topic = Topic(self.participant, "rt/lowcmd", LowCmd_)
        self.commands = [DataReader(self.participant, topic, qos=qos) for topic in (
            self.topic, Topic(self.participant, "rt/arm_sdk", LowCmd_))]
        self.state = DataReader(self.participant, Topic(self.participant, "rt/lowstate", LowState_), qos=qos)
        self.writer = None

    def begin(self):
        from cyclonedds.pub import DataWriter
        self.writer = DataWriter(self.participant, self.topic)

    def end(self):
        self.writer = None

    def external_command(self):
        return any(reader.take(1) for reader in self.commands)

    def latest(self):
        samples = self.state.take(1)
        if samples and hasattr(samples[0], "motor_state"):
            return samples[0]
        return None

    def new_message(self):
        from unitree_sdk2py.idl.default import unitree_hg_msg_dds__LowCmd_
        return unitree_hg_msg_dds__LowCmd_()

    def write(self, packet):
        packet.crc = self.crc.Crc(packet)
        self.writer.write(packet)


class InternalDex1:
    transport = "g1d-internal"

    def __init__(self, bus=None, clock=time.monotonic):
        self.bus = bus or OnboardDDS()
        self.clock = clock
        self.receivers = {}
        self.selected = ()
        self.stamp = None
        self.voltage = {}
        self._tick = None
        self._source = None
        self._quiet_until = self.clock() + 1
        self._fault = NO_DATA

    def listen(self, side, receive):
        self.receivers[side] = receive

    @property
    def blocked(self):
        now = self.clock()
        if self.stamp is None or now - self.stamp >= MAX_AGE:
            return NO_DATA
        if self._fault:
            return self._fault
        if now < self._quiet_until:
            return BUSY
        return ""

    def poll(self):
        now = self.clock()
        if self.bus.external_command():
            self._quiet_until = now + 1.
        msg = self.bus.latest()
        if msg is None:
            return
        source = msg.sample_info.publication_handle
        if self._source is not None and self._source != source:
            self._quiet_until = now + 1.
            self._tick = None
        self._source = source
        # The controller's wall clock can differ from the Jetson's. Only a
        # new hardware tick refreshes our local monotonic feedback deadline.
        if msg.tick == self._tick:
            return
        if self._tick is not None and (msg.tick - self._tick) % (1 << 32) >= 200:
            self._quiet_until = now + 1.
        self._tick, self.stamp = msg.tick, now
        motors = msg.motor_state
        if len(motors) != 35 or msg.mode_machine != 5 or msg.mode_pr != 0:
            self._fault = "整机模式与本机 G1-D 配置不匹配"
            self.voltage.clear()
            for side, receive in self.receivers.items():
                receive(side, None)
            return
        self._fault = ACTIVE if any(m.mode for i, m in enumerate(motors)
                                    if i not in MOTORS.values()) else ""
        for side, receive in self.receivers.items():
            m = motors[MOTORS[side]]
            valid = 0 < m.vol < 100 and m.motorstate == 0
            self.voltage[side] = round(m.vol, 1) if valid else None
            receive(side, m.q if valid else None)

    def prepare(self, sides):
        self.poll()
        if self.blocked:
            raise RuntimeError(self.blocked)
        self.selected = tuple(sides)
        self.bus.begin()

    def send_batch(self, targets):
        if not targets:
            return
        if not self.selected or not targets.keys() <= set(self.selected):
            raise ValueError("未接管该侧夹爪")
        if self.bus.external_command():
            self._quiet_until = self.clock() + 1.
        if self.blocked:
            raise RuntimeError(self.blocked)
        # Every action is a fresh SDK-default packet. Unselected slots have
        # mode=0 and zero gains. Never copy or replay another controller's data.
        packet = self.bus.new_message()
        packet.mode_machine, packet.mode_pr = 5, 0
        for side, q in targets.items():
            if not 0 <= q <= TRAVEL or not self.voltage.get(side):
                raise ValueError("目标或电机状态无效")
            cmd = packet.motor_cmd[MOTORS[side]]
            cmd.mode, cmd.q, cmd.kp, cmd.kd = 1, q, 5., .05
        self.bus.write(packet)

    def release(self):
        self.bus.end()
        self.selected = ()

    def close(self):
        self.release()
        self.receivers.clear()
