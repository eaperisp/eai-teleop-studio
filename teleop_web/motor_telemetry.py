"""Read-only SocketCAN telemetry, isolated from the motor command socket."""

from __future__ import annotations

import math
import socket
import struct
import threading
import time
import uuid
from collections import deque


class MotorTelemetry:
    FRAME = "=IB3x8s"
    STALE_SECONDS = 0.5
    CAPACITY = 15000
    REGISTERS = {7: "master_id", 21: "pmax", 22: "vmax", 23: "tmax"}

    def __init__(self):
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._socket = None
        self.connected = False
        self.error = ""
        self.config = {}
        self.registers = {}
        self._pending = {}
        self.reset()

    def reset(self):
        with self._lock:
            self.stream_id = uuid.uuid4().hex
            self.samples = deque(maxlen=self.CAPACITY)
            self.latest = None
            self._previous = None
            self._angle = 0.0
            self._travel = 0.0
            self._angle_valid = True
            self._sequence = 0
            self._last_stored = -math.inf
            self._last_received = None
            self._segment = 0

    def start(self, config):
        self.close()
        with self._lock:
            self.config = dict(config)
            self.registers = {}
            self._pending = {}
            self.error = ""
            self.reset()
        try:
            can_socket = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            can_socket.settimeout(0.02)
            can_socket.bind((config["can_device"],))
        except (OSError, AttributeError) as exc:
            if "can_socket" in locals():
                can_socket.close()
            self.error = str(exc)
            return
        self._socket = can_socket
        self.connected = True
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(can_socket, self._stop),
                                        daemon=True, name="motor-telemetry")
        self._thread.start()

    def close(self):
        self._stop.set()
        can_socket, thread = self._socket, self._thread
        self._socket = None
        if can_socket is not None:
            can_socket.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)
        self._thread = None
        self.connected = False

    def _run(self, can_socket, stop):
        # Reconnect only the telemetry socket; never issue enable/motion frames.
        while not stop.is_set():
            self._run_connected(can_socket, stop)
            if stop.wait(0.5):
                return
            while not stop.is_set():
                candidate = None
                try:
                    candidate = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
                    candidate.settimeout(0.02)
                    candidate.bind((self.config["can_device"],))
                    if stop.is_set():
                        candidate.close()
                        return
                    can_socket = candidate
                    self._socket = candidate
                    self.connected = True
                    with self._lock:
                        self.registers = {}
                        self._pending = {}
                        self._previous = None
                        self._last_received = None
                        self._angle_valid = False
                        self._segment += 1
                    break
                except OSError as exc:
                    if candidate is not None:
                        candidate.close()
                    self.error = str(exc)
                    if stop.wait(0.5):
                        return

    def _run_connected(self, can_socket, stop):
        next_poll = 0.0
        try:
            while not stop.is_set():
                now = time.monotonic()
                if now >= next_poll:
                    motor_id = int(self.config["can_id"])
                    with self._lock:
                        missing = [rid for rid, name in self.REGISTERS.items()
                                   if name not in self.registers and now - self._pending.get(rid, -math.inf) > 0.5]
                        if missing:
                            rid = missing[0]
                            self._pending[rid] = now
                            payload = bytes([motor_id & 255, motor_id >> 8, 0x33, rid, 0, 0, 0, 0])
                        else:
                            # Manufacturer's status request, not a motion/enable command.
                            payload = bytes([motor_id & 255, motor_id >> 8, 0xCC, 0, 0, 0, 0, 0])
                    can_socket.send(struct.pack(self.FRAME, 0x7FF, 8, payload))
                    next_poll = now + 0.05
                try:
                    raw, _, flags, _ = can_socket.recvmsg(16)
                except TimeoutError:
                    continue
                # SocketCAN marks frames sent by any local socket with MSG_DONTROUTE.
                if flags & socket.MSG_DONTROUTE:
                    continue
                self.receive(raw)
        except OSError as exc:
            if not stop.is_set():
                with self._lock:
                    self.error = str(exc)
        finally:
            can_socket.close()
            self.connected = False

    def receive(self, raw, now=None, timestamp=None):
        now = time.monotonic() if now is None else now
        timestamp = time.time() if timestamp is None else timestamp
        if len(raw) != 16:
            return
        can_id, dlc, data = struct.unpack(self.FRAME, raw)
        if can_id > 0x7FF or can_id == 0x7FF or dlc != 8:
            return
        with self._lock:
            motor_id = int(self.config["can_id"])
            if (data[0] | data[1] << 8) == motor_id and data[2] in (0x33, 0x55):
                rid = data[3]
                if data[2] == 0x33 and rid in self._pending and now - self._pending[rid] <= 1:
                    value = struct.unpack("<I" if rid == 7 else "<f", data[4:])[0]
                    if rid == 7 and 0 <= value <= 0x7FF:
                        self.registers["master_id"] = value
                    elif rid in self.REGISTERS and math.isfinite(value) and value > 0:
                        self.registers[self.REGISTERS[rid]] = value
                return
            # Verify the full motor's master ID; low-nibble motor ID alone can alias.
            if len(self.registers) != len(self.REGISTERS):
                return
            if can_id != self.registers["master_id"] or data[0] & 15 != motor_id & 15:
                return
            state = data[0] >> 4
            if state not in (0, 1, 8, 9, 10, 11, 12, 13, 14):
                return
            p = ((data[1] << 8 | data[2]) / 65535 * 2 - 1) * self.registers["pmax"]
            v = ((data[3] << 4 | data[4] >> 4) / 4095 * 2 - 1) * self.registers["vmax"]
            torque = (((data[4] & 15) << 8 | data[5]) / 4095 * 2 - 1) * self.registers["tmax"]
            self.record(p, v, torque, state, data[6], data[7], now, timestamp)

    def record(self, position, velocity, torque, state, mos_temp, motor_temp, now, timestamp):
        with self._lock:
            # The 12-bit symmetric velocity encoding has no exact zero code.
            deadband = self.registers.get("vmax", 0) / 4095 * 1.01
            integration_velocity = 0.0 if abs(velocity) <= deadband else velocity
            gap = False
            if self._previous is not None:
                previous_time, previous_velocity = self._previous
                dt = now - previous_time
                if dt <= 0:
                    return
                if dt > self.STALE_SECONDS:
                    self._angle_valid = False
                    self._segment += 1
                    gap = True
                else:
                    self._angle += (previous_velocity + integration_velocity) * 0.5 * dt
                    self._travel += (abs(previous_velocity) + abs(integration_velocity)) * 0.5 * dt
            self._previous = (now, integration_velocity)
            self._last_received = now
            self.error = ""
            sample = {
                "timestamp_ms": round(timestamp * 1000), "segment": self._segment,
                "position_rad": position, "velocity_rad_s": velocity, "torque_nm": torque,
                "accumulated_angle_rad": self._angle, "accumulated_turns": self._angle / math.tau,
                "travel_angle_rad": self._travel, "angle_valid": self._angle_valid,
                "state_code": state, "mos_temp_c": mos_temp, "motor_temp_c": motor_temp,
            }
            if now - self._last_stored >= 0.02 or gap:
                self._sequence += 1
                self.samples.append({"sequence": self._sequence, **sample})
                self._last_stored = now
            self.latest = {"sequence": self._sequence, **sample}

    def snapshot(self, after=0, limit=600, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            age = None if self._last_received is None else max(0, now - self._last_received)
            valid = self.connected and age is not None and age <= self.STALE_SECONDS
            latest = dict(self.latest) if self.latest is not None else None
            if latest is not None:
                latest["angle_valid"] = latest["angle_valid"] and valid
            samples = [dict(s) for s in self.samples if s["sequence"] > after][:limit]
            first = self.samples[0]["sequence"] if self.samples else None
            return {
                "schema_version": 1, "stream_id": self.stream_id,
                "channel": self.config.get("can_device"), "motor_id": self.config.get("can_id"),
                "connected": self.connected, "valid": valid,
                "status": "offline" if not self.connected else "waiting" if age is None else "live" if valid else "stale",
                "error": self.error, "feedback_age_ms": None if age is None else round(age * 1000),
                "angle_source": "feedback_velocity_trapezoidal_integration",
                "integration_deadband_rad_s": self.registers.get("vmax", 0) / 4095 * 1.01,
                "angle_scope": "since_stream_start", "device_ranges": dict(self.registers),
                "range_mismatch": {key: {"configured": self.config[key], "device": self.registers[key]}
                                   for key in ("pmax", "vmax", "tmax") if key in self.registers
                                   and not math.isclose(self.config[key], self.registers[key], rel_tol=0.001)},
                "latest": latest, "samples": samples,
                "next_sequence": samples[-1]["sequence"] if samples else after,
                "latest_sequence": self._sequence, "oldest_sequence": first,
                "history_lost": first is not None and after < first - 1,
                "has_more": bool(samples and samples[-1]["sequence"] < self._sequence),
            }
