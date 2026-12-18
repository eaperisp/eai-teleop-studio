"""Official BrainCo SDK Modbus transport for a directly attached Revo2."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from teleop.robot_control.devices.base import HandSide, validate_side

from .sdk import HAND_DOF
from .serial_rtu import SerialRTU


def _invoke(function: Any, *args: Any, **kwargs: Any) -> Any:
    async def call() -> Any:
        result = function(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    return asyncio.run(call())


def _normalize_port(value: Any) -> str:
    port = str(value or "").strip()
    return port.upper() if re.fullmatch(r"COM\d+", port, re.IGNORECASE) else port


_SERIAL_RTU_USB_IDS = {
    ("0403", "6010"),  # FTDI FT2232H used by the BrainCo 485.0/485.1 box
    ("1a86", "7523"),  # CH340 adapters used by earlier installations
}


def _linux_usb_id(port: str) -> tuple[str, str] | None:
    """Return the USB VID/PID that owns a Linux tty, including symlink paths."""

    if not sys.platform.startswith("linux"):
        return None
    try:
        device = (Path("/sys/class/tty") / Path(port).resolve().name / "device").resolve()
        for parent in (device, *device.parents):
            vendor = parent / "idVendor"
            product = parent / "idProduct"
            if vendor.is_file() and product.is_file():
                return vendor.read_text().strip().lower(), product.read_text().strip().lower()
    except OSError:
        pass
    return None


def _uses_serial_rtu(port: str) -> bool:
    return _linux_usb_id(port) in _SERIAL_RTU_USB_IDS


def _decode_ascii_registers(registers: list[int]) -> str:
    raw = b"".join(int(value).to_bytes(2, "big") for value in registers)
    return raw.split(b"\0", 1)[0].decode("ascii", errors="replace").strip()


class _SerialRevo2Client:
    """CRC-complete Revo2 RTU client for Linux USB/RS485 adapters.

    The vendor SDK's receiver can return before a complete FTDI/CH340 frame has
    arrived and leave the remaining bytes for the next request.  This client
    reads and validates complete frames.  It also reads identity through raw,
    documented Revo2 registers, so entering compatibility mode does not depend
    on a successful (and potentially frame-desynchronising) SDK transaction.
    """

    def __init__(self, port: str, slave_id: int, side: HandSide, library: Any) -> None:
        self._registers = library.RegAddrRevo2
        self._library = library
        self._serial = SerialRTU(port)
        try:
            unit_mode = self._serial.read_holding_registers(
                slave_id, int(self._registers.UnitMode), 1
            )
            if unit_mode != [0]:
                raise RuntimeError(
                    "直接串口模式要求设备使用归一化单位，请先检查灵巧手单位配置"
                )
            self._device_info = self._read_device_info(slave_id, side)
        except Exception:
            self.close()
            raise

    def _read_device_info(self, slave_id: int, expected_side: HandSide) -> Any:
        sku_value = self._serial.read_holding_registers(
            slave_id, int(self._registers.SkuType), 1
        )[0]
        try:
            sku = self._library.SkuType(sku_value)
        except Exception as exc:
            raise RuntimeError(f"设备返回未知 SKU 类型 {sku_value}") from exc

        sku_name = str(sku)
        if sku_name.endswith("Left"):
            actual_side: HandSide = "left"
        elif sku_name.endswith("Right"):
            actual_side = "right"
        else:
            raise RuntimeError(f"无法从设备 SKU 判断左右手: {sku_name}")
        if actual_side != expected_side:
            raise RuntimeError(
                f"串口设备为 {actual_side} 手，但当前配置要求 {expected_side} 手"
            )

        firmware = _decode_ascii_registers(
            self._serial.read_input_registers(
                slave_id, int(self._registers.GetFwVersion), 3
            )
        )
        serial_number = _decode_ascii_registers(
            self._serial.read_input_registers(slave_id, int(self._registers.GetSn), 10)
        )
        if not firmware or not serial_number:
            raise RuntimeError("设备身份寄存器返回空的序列号或固件版本")
        return SimpleNamespace(
            serial_number=serial_number,
            firmware_version=firmware,
            # The raw registers establish that this is a Revo2 device, but do
            # not safely distinguish Basic from the optional touch variants.
            hardware_type="Revo2",
            hand_type=f"HandType.{actual_side.title()}",
            sku_type=sku_name,
        )

    def get_device_info(self, _slave_id: int) -> Any:
        return self._device_info

    def get_motor_status(self, slave_id: int) -> Any:
        positions = self._serial.read_input_registers(
            slave_id, int(self._registers.GetNowPosition), HAND_DOF
        )
        return SimpleNamespace(positions=positions)

    def set_finger_positions_and_durations(
        self, slave_id: int, positions: list[int], durations: list[int]
    ) -> None:
        if len(positions) != HAND_DOF or len(durations) != HAND_DOF:
            raise ValueError("设备指令必须包含完整的 6 路位置和时间")
        # Revo2 wire format is p0,t0,p1,t1,...,p5,t5.
        values = [value for pair in zip(positions, durations) for value in pair]
        self._serial.write_registers(
            slave_id, int(self._registers.PositionWithDuration), values
        )

    def set_finger_speeds(self, slave_id: int, speeds: list[int]) -> None:
        if len(speeds) != HAND_DOF:
            raise ValueError("设备指令必须包含完整的 6 路速度")
        self._serial.write_registers(
            slave_id, int(self._registers.Speed), [speed & 0xFFFF for speed in speeds]
        )

    def close(self) -> None:
        self._serial.close()


class BraincoModbusTransport:
    def __init__(
        self,
        port: str | None = None,
        slave_id: int = 127,
        side: str = "right",
        strict_port: bool = False,
    ) -> None:
        self.port = _normalize_port(port) or None
        self.slave_id = max(1, min(247, int(slave_id)))
        self.side = validate_side(side)
        self.strict_port = bool(strict_port)
        self._lock = threading.RLock()
        self._library: Any = None
        self._open_modbus: Any = None
        self._client: Any = None
        self._connected = False
        self._error = ""
        self._sdk_version = "未安装"
        self._device_info: dict[str, Any] = {}
        self._positions = [0.0] * HAND_DOF
        self._targets = [0.0] * HAND_DOF
        self._command_active = False
        self._motor_states = []
        self._motor_speeds = []
        self._motor_currents = []
        self._last_state_at: float | None = None
        self._load_sdk()

    @property
    def sdk_available(self) -> bool:
        return self._library is not None and self._open_modbus is not None

    def connect(self) -> dict[str, Any]:
        with self._lock:
            if self._connected:
                return {"ok": True, "message": "Revo2 已连接", "port": self.port}
            if not self.sdk_available:
                raise RuntimeError(
                    "当前 Python 环境未安装官方 bc_stark_sdk，无法使用 USB / Modbus 模式："
                    f"{sys.executable}"
                )

            baudrate = getattr(self._library, "Baudrate", None)
            baud = getattr(baudrate, "Baud460800", baudrate)
            available = self.available_ports()
            candidates = ([self.port] if self.port else []) + [
                candidate for candidate in available if candidate != self.port
            ]
            if self.strict_port:
                if not self.port:
                    raise RuntimeError("独立串口模式必须指定端口")
                candidates = [self.port]
            if not candidates:
                raise RuntimeError("未发现可用串口，请连接设备或手动填写端口")

            failures: list[str] = []
            for candidate in candidates:
                client = None
                try:
                    if _uses_serial_rtu(candidate):
                        # Do not open the vendor SDK first on FTDI/CH340.  A
                        # failed identity read leaves bytes in its receive
                        # buffer and corrupts the following motor-state frame.
                        client = _SerialRevo2Client(
                            candidate, self.slave_id, self.side, self._library
                        )
                    else:
                        client = _invoke(self._open_modbus, port_name=candidate, baudrate=baud)
                    info = _invoke(client.get_device_info, self.slave_id)
                    motor_status = _invoke(client.get_motor_status, self.slave_id)
                    positions = self._raw_positions(motor_status)
                    self._client = client
                    self.port = candidate
                    self._positions = positions
                    self._last_state_at = time.time()
                    self._targets = positions[:]
                    self._command_active = False
                    self._device_info = {
                        "serial_number": str(getattr(info, "serial_number", "")),
                        "firmware_version": str(getattr(info, "firmware_version", "")),
                        "hardware_type": str(getattr(info, "hardware_type", "")),
                        "hand_type": str(getattr(info, "hand_type", "")),
                        "sku_type": str(getattr(info, "sku_type", "")),
                    }
                    self._connected = True
                    self._error = ""
                    return {
                        "ok": True,
                        "message": f"Revo2 已通过 {candidate} 连接",
                        "transport": "modbus",
                        "port": candidate,
                        "side": self.side,
                    }
                except Exception as exc:
                    self._close_client(client)
                    failures.append(f"{candidate}: {exc}")
            self._error = "；".join(failures)
            raise RuntimeError(f"连接 Revo2 失败：{self._error}")

    def disconnect(self) -> dict[str, Any]:
        with self._lock:
            self._close_client(self._client)
            self._client = None
            self._connected = False
            self._command_active = False
        return {"ok": True, "message": "Revo2 已断开"}

    def command(self, side: HandSide, positions: list[float], duration_ms: int = 500) -> list[float]:
        with self._lock:
            self._require_connected()
            if side != self.side:
                raise RuntimeError(f"当前直连设备配置为 {self.side} 手")
            duration = max(50, min(5000, int(duration_ms)))
            try:
                self._read_positions()
            except Exception as exc:
                self._communication_failed(f"下发前读取状态失败: {exc}")
                raise RuntimeError(self._error) from exc
            if all(abs(target - current) <= 0.0005 for target, current in zip(positions, self._positions)):
                self._targets = self._positions[:]
                self._command_active = False
                return positions[:]
            raw = [round(value * 1000) for value in positions]
            try:
                result = _invoke(
                    self._client.set_finger_positions_and_durations,
                    self.slave_id,
                    raw,
                    [duration] * HAND_DOF,
                )
                if result is False:
                    raise RuntimeError("SDK 拒绝写入姿态")
                # SDK 2.0.3 can log a failed write without raising. Verify the
                # link before reporting success; never replay a motion command.
                self._read_positions()
            except Exception as exc:
                self._communication_failed(f"姿态下发未确认: {exc}")
                raise RuntimeError(self._error) from exc
            self._targets = positions[:]
            self._command_active = True
            return positions[:]

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._connected:
                try:
                    self._read_positions()
                    if self._command_active and all(
                        abs(target - current) <= 0.002
                        for target, current in zip(self._targets, self._positions)
                    ):
                        self._command_active = False
                    self._error = ""
                except Exception as exc:
                    self._communication_failed(f"读取状态失败: {exc}")
            return {
                "ok": True,
                "connected": self._connected,
                "transport": "modbus",
                "mode": "hardware",
                "hands": {
                    self.side: {
                        "enabled": True,
                        "online": self._connected and not self._error,
                        "positions": self._positions[:],
                        "targets": self._targets[:],
                        "motor_states": self._motor_states[:],
                        "motor_speeds": self._motor_speeds[:],
                        "motor_currents": self._motor_currents[:],
                        "command_active": self._command_active,
                        "last_state_at": self._last_state_at,
                    }
                },
                "port": self.port,
                "slave_id": self.slave_id,
                "sdk_available": self.sdk_available,
                "sdk_version": self._sdk_version,
                "device": dict(self._device_info),
                "error": self._error,
            }

    def calibrate(self) -> dict[str, Any]:
        with self._lock:
            self._require_connected()
            calibrate_position = getattr(self._client, "calibrate_position", None)
            if not callable(calibrate_position):
                raise RuntimeError("当前 Revo2 连接方式不支持位置校准")
            _invoke(calibrate_position, self.slave_id)
            # Firmware passes through an intermediate idle phase before finalizing.
            time.sleep(5.0)
            stable = 0
            previous = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                self._read_positions()
                idle = not any(abs(v) > 2 for v in self._motor_speeds)
                stable = stable + 1 if idle and previous is not None and all(abs(a-b) <= .002 for a,b in zip(previous,self._positions)) else 0
                if any('stall' in value.lower() for value in self._motor_states):
                    raise RuntimeError('校准过程中电机堵转，请检查手指周围是否有障碍')
                if stable >= 3:
                    self._targets = self._positions[:]
                    self._command_active = False
                    return {'ok': True, 'positions': self._positions[:], 'message': '位置校准完成；进入遥操时仍会检查预设到位'}
                previous = self._positions[:]
                time.sleep(.2)
            raise RuntimeError('位置校准等待稳定反馈超时，请检查机械手')

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._require_connected()
            if not self._command_active:
                return {"ok": True, "message": "当前没有执行中的运动"}
            try:
                result = _invoke(self._client.set_finger_speeds, self.slave_id, [0] * HAND_DOF)
                if result is False:
                    raise RuntimeError("SDK 拒绝写入停止指令")
                self._read_positions()
            except Exception as exc:
                self._communication_failed(f"停止指令未确认: {exc}")
                raise RuntimeError(self._error) from exc
            self._targets = self._positions[:]
            self._command_active = False
        return {"ok": True, "message": "已发送停止指令"}

    def available_ports(self) -> list[str]:
        ports: list[str] = []
        list_ports = getattr(self._library, "list_available_ports", None)
        if list_ports is not None:
            try:
                raw = _invoke(list_ports)
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                entries = json.loads(raw) if isinstance(raw, str) else raw
                for entry in entries or []:
                    value = entry.get("port_name") if isinstance(entry, dict) else str(entry)
                    if value:
                        ports.append(_normalize_port(value))
            except Exception:
                pass

        try:
            import winreg

            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM")
            index = 0
            while True:
                try:
                    _, value, _ = winreg.EnumValue(key, index)
                    ports.append(_normalize_port(value))
                    index += 1
                except OSError:
                    break
            winreg.CloseKey(key)
        except (ImportError, OSError):
            pass

        unique = list(dict.fromkeys(ports))
        channel_b = self._ftdi_channel_b_ports(unique)

        def port_number(value: str) -> int:
            match = re.search(r"\d+", value)
            return int(match.group()) if match else 0

        ordered_b = sorted(set(channel_b), key=port_number, reverse=True)
        remaining = sorted((value for value in unique if value not in ordered_b), key=port_number, reverse=True)
        return ordered_b + remaining

    def _load_sdk(self) -> None:
        try:
            self._library = importlib.import_module("bc_stark_sdk.main_mod")
            self._sdk_version = str(getattr(self._library, "__version__", "2.x"))
        except Exception:
            return
        for module_name in ("revo2.revo2_utils", "revo2_utils"):
            try:
                module = importlib.import_module(module_name)
                self._open_modbus = getattr(module, "open_modbus_revo2")
                break
            except Exception:
                continue
        if self._open_modbus is None:
            self._open_modbus = getattr(self._library, "modbus_open", None)

    def _ftdi_channel_b_ports(self, available: list[str]) -> list[str]:
        result: list[str] = []
        try:
            import winreg

            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\FTDIBUS")
            index = 0
            while True:
                try:
                    instance = winreg.EnumKey(root, index)
                    index += 1
                except OSError:
                    break
                if "VID_0403+PID_6010" not in instance.upper() or not instance.endswith("&2"):
                    continue
                try:
                    params = winreg.OpenKey(root, instance + r"\0000\Device Parameters")
                    value, _ = winreg.QueryValueEx(params, "PortName")
                    winreg.CloseKey(params)
                    candidate = str(value).upper()
                    if candidate in available:
                        result.append(candidate)
                except OSError:
                    continue
            winreg.CloseKey(root)
        except (ImportError, OSError):
            pass
        return result

    def _raw_positions(self, status: Any) -> list[float]:
        raw = [int(value) for value in list(status.positions)[:HAND_DOF]]
        if len(raw) != HAND_DOF:
            raise RuntimeError("设备未返回完整的 6 路关节状态")
        return [max(0.0, min(1.0, value / 1000.0)) for value in raw]

    def _read_positions(self) -> None:
        raw = _invoke(self._client.get_motor_status, self.slave_id)
        self._positions = self._raw_positions(raw)
        self._motor_states = [str(value) for value in getattr(raw, 'states', [])]
        self._motor_speeds = list(getattr(raw, 'speeds', []))
        self._motor_currents = list(getattr(raw, 'currents', []))
        self._last_state_at = time.time()
        self._error = ""

    def _communication_failed(self, message: str) -> None:
        self._error = f"{message}；通信已断开，请检查串口占用后重新连接"
        self._connected = False
        self._command_active = False
        self._close_client(self._client)
        self._client = None

    def _close_client(self, client: Any) -> None:
        if client is None:
            return
        try:
            if isinstance(client, _SerialRevo2Client):
                client.close()
                return
            close = getattr(self._library, "modbus_close", None)
            if close is not None:
                _invoke(close, client)
            elif hasattr(client, "close"):
                client.close()
        except Exception:
            pass

    def _require_connected(self) -> None:
        if not self._connected or self._client is None:
            raise RuntimeError("Revo2 尚未连接")


__all__ = ["BraincoModbusTransport"]
