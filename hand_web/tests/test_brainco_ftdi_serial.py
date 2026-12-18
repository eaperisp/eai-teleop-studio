from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from teleop.robot_control.devices.brainco import modbus_transport as modbus


def _words(text: str, count: int) -> list[int]:
    raw = text.encode("ascii").ljust(count * 2, b"\0")
    return [int.from_bytes(raw[index:index + 2], "big") for index in range(0, len(raw), 2)]


class _FakeSku:
    _names = {1: "MediumRight", 2: "MediumLeft", 3: "SmallRight", 4: "SmallLeft"}

    def __init__(self, value: int) -> None:
        if value not in self._names:
            raise ValueError(value)
        self.value = value

    def __str__(self) -> str:
        return f"SkuType.{self._names[self.value]}"


def _library(port: str = "/dev/brainco-left") -> SimpleNamespace:
    return SimpleNamespace(
        Baudrate=SimpleNamespace(Baud460800=460800),
        RegAddrRevo2=SimpleNamespace(
            UnitMode=937,
            SkuType=901,
            GetFwVersion=3000,
            GetSn=3010,
            GetNowPosition=2000,
            PositionWithDuration=1010,
            Speed=1034,
        ),
        SkuType=_FakeSku,
        list_available_ports=lambda: json.dumps([{"port_name": port}]),
        modbus_close=Mock(),
    )


class BraincoFtdiSerialTests(unittest.TestCase):
    @patch.object(modbus, "_linux_usb_id", return_value=("0403", "6010"))
    def test_ftdi_and_ch340_select_crc_complete_transport(self, usb_id):
        self.assertTrue(modbus._uses_serial_rtu("/dev/brainco-left"))
        usb_id.return_value = ("1a86", "7523")
        self.assertTrue(modbus._uses_serial_rtu("/dev/ttyUSB0"))
        usb_id.return_value = ("1234", "5678")
        self.assertFalse(modbus._uses_serial_rtu("/dev/ttyUSB0"))

    @patch.object(modbus, "SerialRTU")
    def test_raw_registers_supply_identity_side_and_positions(self, serial_type):
        serial = serial_type.return_value
        serial.read_holding_registers.side_effect = [[0], [2]]
        serial.read_input_registers.side_effect = [
            _words("1.0.22", 3),
            _words("BCXRL5226J260002B", 10),
            [400, 399, 49, 49, 49, 49],
        ]

        client = modbus._SerialRevo2Client(
            "/dev/brainco-left", 126, "left", _library()
        )
        info = client.get_device_info(126)
        status = client.get_motor_status(126)

        self.assertEqual(info.serial_number, "BCXRL5226J260002B")
        self.assertEqual(info.firmware_version, "1.0.22")
        self.assertEqual(info.hand_type, "HandType.Left")
        self.assertEqual(info.sku_type, "SkuType.MediumLeft")
        self.assertEqual(info.hardware_type, "Revo2")
        self.assertEqual(status.positions, [400, 399, 49, 49, 49, 49])
        self.assertEqual(
            serial.read_holding_registers.call_args_list,
            [call(126, 937, 1), call(126, 901, 1)],
        )
        client.close()
        serial.close.assert_called_once_with()

    @patch.object(modbus, "SerialRTU")
    def test_side_mismatch_is_rejected_before_any_motion_write(self, serial_type):
        serial = serial_type.return_value
        serial.read_holding_registers.side_effect = [[0], [2]]

        with self.assertRaisesRegex(RuntimeError, "设备为 left 手"):
            modbus._SerialRevo2Client("/dev/ttyUSB0", 126, "right", _library())

        serial.write_registers.assert_not_called()
        serial.close.assert_called_once_with()

    @patch.object(modbus, "SerialRTU")
    def test_position_and_stop_writes_use_revo2_register_layout(self, serial_type):
        serial = serial_type.return_value
        serial.read_holding_registers.side_effect = [[0], [2]]
        serial.read_input_registers.side_effect = [
            _words("1.0.22", 3),
            _words("BCXRL5226J260002B", 10),
        ]
        client = modbus._SerialRevo2Client(
            "/dev/brainco-left", 126, "left", _library()
        )

        client.set_finger_positions_and_durations(
            126,
            [100, 200, 300, 400, 500, 600],
            [101, 202, 303, 404, 505, 606],
        )
        client.set_finger_speeds(126, [0] * 6)

        self.assertEqual(
            serial.write_registers.call_args_list,
            [
                call(
                    126,
                    1010,
                    [100, 101, 200, 202, 300, 303, 400, 404, 500, 505, 600, 606],
                ),
                call(126, 1034, [0] * 6),
            ],
        )

    @patch.object(modbus, "SerialRTU")
    @patch.object(modbus, "_uses_serial_rtu", return_value=True)
    @patch.object(modbus.BraincoModbusTransport, "_load_sdk")
    def test_ftdi_connect_never_opens_vendor_serial_receiver(
        self, _load_sdk, _select_serial, serial_type
    ):
        serial = serial_type.return_value
        serial.read_holding_registers.side_effect = [[0], [2]]
        serial.read_input_registers.side_effect = [
            _words("1.0.22", 3),
            _words("BCXRL5226J260002B", 10),
            [400, 399, 49, 49, 49, 49],
            [400, 399, 49, 49, 49, 49],
        ]
        transport = modbus.BraincoModbusTransport(
            port="/dev/brainco-left", slave_id=126, side="left"
        )
        transport._library = _library()
        transport._open_modbus = Mock(side_effect=AssertionError("vendor receiver opened"))

        result = transport.connect()

        self.assertTrue(result["ok"])
        transport._open_modbus.assert_not_called()
        status = transport.status()
        self.assertTrue(status["hands"]["left"]["online"])
        self.assertEqual(status["device"]["serial_number"], "BCXRL5226J260002B")
        self.assertEqual(status["device"]["hardware_type"], "Revo2")
        with self.assertRaisesRegex(RuntimeError, "不支持位置校准"):
            transport.calibrate()
        serial.write_registers.assert_not_called()
        transport.disconnect()
        serial.close.assert_called_once_with()
        transport._library.modbus_close.assert_not_called()


if __name__ == "__main__":
    unittest.main()
