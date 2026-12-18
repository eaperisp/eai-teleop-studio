"""Dex1-1 joint control shared by XR and the standalone teleop Web console.

No motion thread or target queue. Only a fresh input sample can publish a step.
"""
from __future__ import annotations

import math
import socket
import threading
import time

SIDES = ("left", "right")
TRAVEL = 5.4  # calibrated Dex1 position in rad, closed to fully open
MAX_LEAD = 0.18
MAX_SPEED = 2.7  # rad/s
MAX_AGE = 0.2


def init_dds(interface, domain=0):
    """Some Jetson SDK builds hardcode a root-owned trace in /tmp."""
    from unitree_sdk2py.core import channel

    config = getattr(channel, "ChannelConfigHasInterface", "")
    if "/tmp/cdds.LOG" in config:
        channel.ChannelConfigHasInterface = config.replace(
            "/tmp/cdds.LOG", "stderr").replace(">config<", ">warning<")
    try:
        channel.ChannelFactoryInitialize(domain, networkInterface=interface)
    finally:
        if config:
            channel.ChannelConfigHasInterface = config


def opening(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("开度必须在 0 到 1 之间")
    return float(value)


def xr_opening(mode, state):
    """Raw Vuer State. Missing input must never default to a full movement."""
    if not isinstance(state, dict):
        return None
    if mode == "controller":
        # Side grip acts as a deadman for the corresponding trigger.
        if state.get("squeeze") is not True:
            return None
        return 1 - opening(state.get("triggerValue"))
    if mode != "hand" or "pinchValue" not in state:
        return None
    # Preserve the existing 5..7 cm mapping. Vuer sends distances in metres.
    distance = state["pinchValue"]
    if type(distance) not in (int, float) or not 0 <= distance <= 0.3:
        return None
    return min(1., max(0., (distance - .05) / .02))


class DDS:
    """The application initializes ChannelFactory (domain 0, or 1 for sim)."""

    def __init__(self):
        self.readers = []
        self.writers = {}

    def listen(self, side, receive):
        from unitree_sdk2py.core.channel import ChannelSubscriber
        from unitree_sdk2py.idl.unitree_go.msg.dds_ import MotorStates_

        def on_state(msg):
            receive(side, msg.states[0].q if len(msg.states) == 1 else None)

        reader = ChannelSubscriber(f"rt/dex1/{side}/state", MotorStates_)
        reader.Init(on_state)
        self.readers.append(reader)

    def prepare(self, sides):
        # SDK writer initialization sleeps 200 ms. Never do that in the
        # command path; registration alone does not publish any command.
        for side in sides:
            from unitree_sdk2py.core.channel import ChannelPublisher
            from unitree_sdk2py.idl.default import unitree_go_msg_dds__MotorCmd_
            from unitree_sdk2py.idl.unitree_go.msg.dds_ import MotorCmds_

            writer = ChannelPublisher(f"rt/dex1/{side}/cmd", MotorCmds_)
            writer.Init()
            msg = MotorCmds_()
            motor = unitree_go_msg_dds__MotorCmd_()
            motor.dq = motor.tau = 0.0
            motor.kp, motor.kd = 5.0, 0.05
            msg.cmds = [motor]
            self.writers[side] = writer, msg

    def send_batch(self, targets):
        for side, q in targets.items():
            writer, msg = self.writers[side]
            msg.cmds[0].q = q
            if writer.Write(msg) is False:
                raise RuntimeError(f"Dex1 {side} DDS 发布失败")

    def release(self):
        for writer, _ in self.writers.values():
            writer.Close()
        self.writers.clear()

    def close(self):
        for reader in self.readers:
            reader.Close()
        self.readers.clear()


class Dex1:
    def __init__(self, sides=SIDES, *, io=None, clock=time.monotonic, simulation=False):
        self.sides = tuple(sides)
        if not self.sides or not set(self.sides) <= set(SIDES):
            raise ValueError("请选择左侧或右侧夹爪")
        self.io = io or DDS()
        self.clock = clock
        self.simulation = simulation
        self._guard = threading.Lock()
        self._samples = {}
        self._sent = {}
        self._lock = None
        self.owned = False
        for side in self.sides:
            self.io.listen(side, self._receive)

    def _receive(self, side, q):
        with self._guard:
            if type(q) in (int, float) and math.isfinite(q) and -.18 <= q <= TRAVEL + .18:
                self._samples[side] = (q, self.clock())
            else:
                self._samples.pop(side, None)

    def snapshot(self):
        with self._guard:
            now = self.clock()
            result = {}
            for side in self.sides:
                q, stamp = self._samples.get(side, (None, None))
                age = now - stamp if stamp is not None else None
                online = age is not None and 0 <= age < MAX_AGE
                last = self._sent.get(side)
                cmd = last[0] if online and last and now - last[1] < MAX_AGE else None
                result[side] = dict(online=online, q=q if online else None, command=cmd,
                                    age_ms=round(age * 1000) if age is not None else None)
            return result

    def wait_ready(self, timeout=3.):
        deadline = time.monotonic() + timeout
        while True:
            missing = [side for side, s in self.snapshot().items() if not s["online"]]
            if not missing:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Dex1 无有效反馈 {', '.join(missing)}，请检查串口、桥接服务和 DDS 网卡")
            time.sleep(.02)

    def acquire(self, selected=None):
        if self.owned:
            raise RuntimeError("夹爪控制权已被占用")
        # Linux abstract socket: exclusive across the two local applications,
        # released by the kernel on process death. Never create a lock file.
        if not self.simulation:
            lock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                lock.bind("\0eai-teleop-dex1-domain0")
            except OSError as exc:
                lock.close()
                raise RuntimeError("其他本体进程正在控制 Dex1") from exc
            self._lock = lock
        self.owned = True
        try:
            self.io.prepare(selected or self.sides)
        except Exception:
            self.release()
            raise

    def xr_step(self, samples, mode, ready):
        targets = {}
        now = self.clock()
        if ready:
            for side in self.sides:
                stamp, value, grip = samples[side][:]
                if stamp > 0 and 0 <= now - stamp < MAX_AGE:
                    target = xr_opening(mode, {"triggerValue": value, "squeeze": bool(grip),
                                               "pinchValue": value})
                    if target is not None:
                        targets[side] = target
        if any(not s["online"] for s in self.snapshot().values()):
            raise RuntimeError("Dex1 反馈丢失，停止遥操作")
        return self.step(targets)

    @staticmethod
    def record(snapshot, side):
        if side not in snapshot:
            return [], []
        s = snapshot[side]
        if not s["online"]:
            raise RuntimeError(f"Dex1 {side} 无有效反馈，无法记录")
        # Preserve the one-dimensional dataset schema when grip is released.
        return [s["q"]], [s["command"] if s["command"] is not None else s["q"]]

    def step(self, targets):
        if not self.owned:
            raise RuntimeError("未获取控制权")
        if not isinstance(targets, dict) or not targets.keys() <= set(self.sides):
            raise ValueError("夹爪侧别无效")
        desired = {side: opening(value) * TRAVEL for side, value in targets.items()}
        state = self.snapshot()
        if any(not state[side]["online"] for side in desired):
            self._sent.clear()
            raise RuntimeError("夹爪反馈中断，已停止发送")
        now = self.clock()
        targets_rad = {}
        for side in self.sides:
            if side not in desired:
                self._sent.pop(side, None)
                continue
            q = min(TRAVEL, max(0., state[side]["q"]))
            prev, stamp = self._sent.get(side, (q, now - .01))
            if now - stamp >= MAX_AGE:
                prev, stamp = q, now - .01
            distance = MAX_SPEED * min(.05, max(0., now - stamp))
            target = min(prev + distance, max(prev - distance, desired[side]))
            target = min(q + MAX_LEAD, max(q - MAX_LEAD, target))
            targets_rad[side] = target
        if targets_rad:
            self.io.send_batch(targets_rad)
            self._sent.update({side: (q, now) for side, q in targets_rad.items()})
        return self.snapshot()

    def release(self):
        self._sent.clear()
        if self.owned:
            self.owned = False
            try:
                self.io.release()
            finally:
                if self._lock:
                    self._lock.close()
                    self._lock = None

    def close(self):
        self.release()
        self.io.close()
