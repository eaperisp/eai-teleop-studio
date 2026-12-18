from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from teleop.robot_control.devices.brainco.modbus_transport import BraincoModbusTransport


class ModbusFailureTests(unittest.TestCase):
    def setUp(self):
        with patch.object(BraincoModbusTransport, "_load_sdk"):
            self.transport = BraincoModbusTransport(side="left", slave_id=126)
        self.client = Mock()
        self.client.get_motor_status.return_value = SimpleNamespace(positions=[500] * 6)
        self.client.set_finger_positions_and_durations.return_value = None
        self.transport._client = self.client
        self.transport._connected = True
        self.transport._positions = [0.5] * 6
        self.transport._targets = [0.5] * 6

    def test_failed_read_disconnects_and_preserves_feedback_timestamp(self):
        self.transport.status()
        last_good = self.transport._last_state_at
        self.client.get_motor_status.side_effect = RuntimeError("BrokenPipe")
        status = self.transport.status()
        self.assertFalse(status["connected"])
        self.assertFalse(status["hands"]["left"]["online"])
        self.assertEqual(status["hands"]["left"]["last_state_at"], last_good)
        self.client.close.assert_called_once()
        self.assertIsNone(self.transport._client)

    def test_failed_preflight_never_writes_even_for_cached_noop(self):
        self.client.get_motor_status.side_effect = RuntimeError("BrokenPipe")
        with self.assertRaisesRegex(RuntimeError, "下发前读取状态失败"):
            self.transport.command("left", [0.5] * 6)
        self.client.set_finger_positions_and_durations.assert_not_called()
        self.assertFalse(self.transport._connected)

    def test_sdk_silent_write_failure_is_not_reported_as_success_or_replayed(self):
        self.client.get_motor_status.side_effect = [
            SimpleNamespace(positions=[500] * 6), RuntimeError("BrokenPipe"),
        ]
        with self.assertRaisesRegex(RuntimeError, "姿态下发未确认"):
            self.transport.command("left", [0.7] * 6)
        self.client.set_finger_positions_and_durations.assert_called_once()
        self.assertEqual(self.transport._targets, [0.5] * 6)
        self.assertFalse(self.transport._command_active)
        self.assertFalse(self.transport._connected)

    def test_explicit_write_rejection_is_reported(self):
        self.client.set_finger_positions_and_durations.return_value = False
        with self.assertRaisesRegex(RuntimeError, "SDK 拒绝写入姿态"):
            self.transport.command("left", [0.7] * 6)
        self.assertFalse(self.transport._connected)

    def test_successful_write_updates_target_after_fresh_feedback(self):
        self.assertEqual(self.transport.command("left", [0.7] * 6), [0.7] * 6)
        self.assertEqual(self.client.get_motor_status.call_count, 2)
        self.assertEqual(self.transport._targets, [0.7] * 6)
        self.assertTrue(self.transport._connected)
        self.assertTrue(self.transport._command_active)

    def test_stop_failure_is_not_reported_as_success(self):
        self.transport._command_active = True
        self.client.get_motor_status.side_effect = RuntimeError("BrokenPipe")
        with self.assertRaisesRegex(RuntimeError, "停止指令未确认"):
            self.transport.stop()
        self.client.set_finger_speeds.assert_called_once_with(126, [0] * 6)
        self.assertFalse(self.transport._connected)


if __name__ == "__main__":
    unittest.main()
