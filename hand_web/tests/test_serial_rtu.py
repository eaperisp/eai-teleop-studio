from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from copy import deepcopy
import errno
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from teleop.robot_control.devices.brainco import serial_rtu
from teleop.robot_control.devices.brainco.serial_rtu import SerialRTU, _crc16


def frame(payload: bytes) -> bytes:
    return payload + struct.pack("<H", _crc16(payload))


class SerialHarness:
    """Model a serial fd without requiring POSIX or physical hardware."""

    def __init__(self, *chunks: bytes, write_limit: int = 65535, responses=None) -> None:
        self.chunks = deque(chunks)
        self.responses = deque(responses or [])
        self.now = 0.0
        self.write_limit = write_limit
        self.writes = []
        self.original = [1, 2, 3, 4, 5, 6, [7] * 32]
        self.settings = deepcopy(self.original)
        self.termios = SimpleNamespace(
            B460800=4100, CS8=48, CREAD=128, CLOCAL=2048,
            VMIN=6, VTIME=5, TCSANOW=0, TCIFLUSH=0,
            TIOCEXCL=0x540C, TIOCNXCL=0x540D,
            tcgetattr=Mock(side_effect=lambda _fd: self.settings),
            tcsetattr=Mock(side_effect=self.configure), tcflush=Mock(),
        )
        self.fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=Mock(), ioctl=Mock())
        self.closed = Mock()
        self.slept = Mock(side_effect=self.advance)
        self.selected = Mock(side_effect=self.select)

    def select(self, readable, writable, exceptional, timeout):
        return (readable if self.chunks else [], writable, [])

    def advance(self, delay):
        self.now += delay

    def configure(self, fd, when, settings):
        self.settings = deepcopy(settings)
        # Model Linux cfsetospeed adding CBAUD bits and canonical cc values.
        self.settings[2] |= self.settings[5]
        for index in (self.termios.VMIN, self.termios.VTIME):
            value = self.settings[6][index]
            self.settings[6][index] = bytes([value]) if isinstance(value, int) else value

    def read(self, fd, count):
        chunk = self.chunks.popleft()
        if len(chunk) > count:
            self.chunks.appendleft(chunk[count:])
        return chunk[:count]

    def write(self, fd, data):
        accepted = data[:self.write_limit]
        self.writes.append(accepted)
        if self.responses:
            self.chunks.extend(self.responses.popleft())
        return len(accepted)

    def __enter__(self):
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict("sys.modules", termios=self.termios, fcntl=self.fcntl))
        for name, value in {"O_NOCTTY": 256, "O_NONBLOCK": 2048}.items():
            self.stack.enter_context(patch.object(serial_rtu.os, name, value, create=True))
        for name, value in {
            "open": Mock(return_value=42), "close": self.closed,
            "read": self.read, "write": self.write,
        }.items():
            self.stack.enter_context(patch.object(serial_rtu.os, name, value))
        self.stack.enter_context(patch.object(serial_rtu.select, "select", self.selected))
        self.stack.enter_context(patch.object(serial_rtu.time, "sleep", self.slept))
        self.stack.enter_context(patch.object(serial_rtu.time, "monotonic", side_effect=lambda: self.now))
        try:
            self.link = SerialRTU("/dev/ttyUSB0")
        except Exception:
            self.stack.close()
            raise
        return self

    def __exit__(self, *args):
        try:
            self.link.close()
        finally:
            self.stack.close()


class SerialRTUTests(unittest.TestCase):
    def test_crc_known_modbus_request(self):
        self.assertEqual(frame(bytes.fromhex("01 03 00 00 00 0a")).hex(), "01030000000ac5cd")

    def test_open_and_close_only_configure_host_and_restore_original(self):
        with SerialHarness() as serial:
            configured = serial.termios.tcsetattr.call_args.args[2]
            self.assertEqual(configured[:6], [0, 0, 2224, 0, 4100, 4100])
            self.assertEqual(configured[6][6], 0)
            self.assertEqual(configured[6][5], 0)
            self.assertEqual(serial.original[6], [7] * 32)
            serial.link.close()
            serial.link.close()
            self.assertEqual(serial.termios.tcsetattr.call_args.args[2], serial.original)
            serial.closed.assert_called_once_with(42)
            self.assertEqual(serial.writes, [])

    def test_exclusive_lock_precedes_configuration_and_releases_once(self):
        serial = SerialHarness()
        operations = Mock()
        operations.attach_mock(serial.fcntl.flock, "flock")
        operations.attach_mock(serial.fcntl.ioctl, "ioctl")
        operations.attach_mock(serial.termios.tcgetattr, "getattr")
        operations.attach_mock(serial.termios.tcsetattr, "setattr")
        operations.attach_mock(serial.closed, "close")
        with serial:
            self.assertEqual(operations.mock_calls[:3], [
                call.flock(42, serial.fcntl.LOCK_EX | serial.fcntl.LOCK_NB),
                call.ioctl(42, serial.termios.TIOCEXCL), call.getattr(42),
            ])
            serial.link.close()
            serial.link.close()
            self.assertEqual(operations.mock_calls[-3:], [
                call.setattr(42, serial.termios.TCSANOW, serial.original),
                call.ioctl(42, serial.termios.TIOCNXCL), call.close(42),
            ])
            self.assertEqual(serial.fcntl.ioctl.call_count, 2)
            serial.closed.assert_called_once_with(42)
            self.assertEqual(serial.writes, [])

    def test_busy_advisory_lock_fails_before_configuration_or_commands(self):
        serial = SerialHarness()
        serial.fcntl.flock.side_effect = BlockingIOError(errno.EAGAIN, "serial port locked")
        with self.assertRaises(BlockingIOError):
            with serial:
                self.fail("A busy serial port must not open")
        serial.fcntl.ioctl.assert_not_called()
        serial.termios.tcgetattr.assert_not_called()
        serial.termios.tcsetattr.assert_not_called()
        serial.closed.assert_called_once_with(42)
        self.assertEqual(serial.writes, [])

    def test_exclusive_ioctl_failure_closes_without_configuring_or_unlocking_other_owner(self):
        serial = SerialHarness()
        serial.fcntl.ioctl.side_effect = OSError(errno.ENOTTY, "exclusive mode unavailable")
        with self.assertRaises(OSError):
            with serial:
                self.fail("Exclusive mode must not silently degrade")
        serial.fcntl.ioctl.assert_called_once_with(42, serial.termios.TIOCEXCL)
        serial.termios.tcgetattr.assert_not_called()
        serial.closed.assert_called_once_with(42)
        self.assertEqual(serial.writes, [])

    def test_setup_failure_releases_acquired_exclusive_mode(self):
        serial = SerialHarness()
        serial.termios.tcsetattr.side_effect = OSError(errno.EIO, "configuration failed")
        with self.assertRaises(OSError):
            with serial:
                self.fail("Configuration failure must abort the open")
        self.assertEqual(serial.fcntl.ioctl.call_args_list, [
            call(42, serial.termios.TIOCEXCL), call(42, serial.termios.TIOCNXCL),
        ])
        serial.closed.assert_called_once_with(42)
        self.assertEqual(serial.writes, [])

    def test_exclusive_release_failure_still_closes_descriptor(self):
        with SerialHarness() as serial:
            serial.fcntl.ioctl.side_effect = OSError(errno.EIO, "adapter removed")
            serial.link.close()
            serial.link.close()
            serial.closed.assert_called_once_with(42)
            self.assertEqual(serial.fcntl.ioctl.call_count, 2)

    def test_complete_read_frame(self):
        with SerialHarness(frame(bytes.fromhex("7e 04 04 01 f4 03 e8"))) as serial:
            self.assertEqual(serial.link.read_input_registers(126, 100, 2), [500, 1000])
            self.assertEqual(serial.writes, [frame(bytes.fromhex("7e 04 00 64 00 02"))])

    def test_canonical_settings_are_not_rewritten_when_unchanged(self):
        good = frame(bytes.fromhex("7e 04 02 00 2a"))
        with SerialHarness(responses=[[good], [good]]) as serial:
            self.assertEqual(serial.link._expected[2], 2224 | 4100)
            self.assertEqual(serial.link._expected[6][serial.termios.VMIN], b"\x00")
            serial.link.read_input_registers(126, 100, 1)
            serial.link.read_input_registers(126, 100, 1)
            self.assertEqual(serial.termios.tcsetattr.call_count, 1)

    def test_host_settings_drift_restored_before_flush_and_read_or_motion_frame(self):
        for writing in (False, True):
            response = frame(bytes.fromhex("7e 10 00 64 00 01" if writing else "7e 04 02 00 2a"))
            with self.subTest(writing=writing), SerialHarness(response) as serial:
                expected = deepcopy(serial.settings)
                serial.settings[4] = serial.settings[5] = 13  # B9600
                serial.settings[2] = 2224 | 13
                serial.settings[3] = 1
                serial.settings[6][serial.termios.VMIN] = b"\x07"
                self.assertEqual(serial.link._expected, expected)
                operations = Mock()
                operations.attach_mock(serial.termios.tcgetattr, "get")
                operations.attach_mock(serial.termios.tcsetattr, "set")
                operations.attach_mock(serial.termios.tcflush, "flush")
                with patch.object(serial_rtu.os, "write", side_effect=serial.write) as write:
                    operations.attach_mock(write, "write")
                    if writing:
                        serial.link.write_registers(126, 100, [42])
                    else:
                        self.assertEqual(serial.link.read_input_registers(126, 100, 1), [42])
                self.assertEqual(operations.mock_calls[:4], [
                    call.get(42), call.set(42, serial.termios.TCSANOW, expected),
                    call.get(42), call.flush(42, serial.termios.TCIFLUSH),
                ])
                self.assertEqual(serial.settings, expected)
                self.assertEqual(len(serial.writes), 1)
                serial.link.close()
                self.assertEqual(serial.termios.tcsetattr.call_args.args[2], serial.original)

    def test_failed_host_settings_restore_sends_no_motion_frame_or_flush(self):
        with SerialHarness() as serial:
            serial.settings[4] = serial.settings[5] = 13
            serial.termios.tcsetattr.side_effect = OSError(errno.EIO, "restore failed")
            with self.assertRaisesRegex(OSError, "restore failed"):
                serial.link.write_registers(126, 100, [42])
            serial.termios.tcflush.assert_not_called()
            self.assertEqual(serial.writes, [])
            self.assertEqual(serial.termios.tcsetattr.call_count, 2)  # init + one restore

    def test_ineffective_host_settings_restore_sends_no_motion_frame(self):
        with SerialHarness() as serial:
            serial.settings[4] = serial.settings[5] = 13
            serial.termios.tcsetattr.side_effect = lambda *_args: None
            with self.assertRaisesRegex(OSError, "did not restore correctly"):
                serial.link.write_registers(126, 100, [42])
            serial.termios.tcflush.assert_not_called()
            self.assertEqual(serial.writes, [])

    def test_fragmented_read_header_payload_and_crc(self):
        response = frame(bytes.fromhex("7e 04 04 00 00 ff ff"))
        with SerialHarness(*(bytes([byte]) for byte in response)) as serial:
            self.assertEqual(serial.link.read_input_registers(126, 0, 2), [0, 65535])

    def test_read_holding_register_unit_mode(self):
        response = frame(bytes.fromhex("7e 03 02 00 00"))
        with SerialHarness(response[:4], response[4:]) as serial:
            self.assertEqual(serial.link.read_holding_registers(126, 937, 1), [0])
            self.assertEqual(serial.writes, [frame(bytes.fromhex("7e 03 03 a9 00 01"))])

    def test_crc_corruption_rejected(self):
        response = bytearray(frame(bytes.fromhex("7e 04 02 00 01")))
        response[-1] ^= 1
        with SerialHarness(responses=[[bytes(response)]] * 3) as serial:
            with self.assertRaisesRegex(OSError, "CRC"):
                serial.link.read_input_registers(126, 0, 1)

    def test_truncated_read_stops_after_three_attempts(self):
        with SerialHarness(bytes.fromhex("7e 04 02 00")) as serial:
            with self.assertRaises(TimeoutError):
                serial.link.read_input_registers(126, 0, 1)
            self.assertEqual(len(serial.writes), 3)
            self.assertEqual(serial.slept.call_count, 2)

    def test_modbus_exception_frames_rejected(self):
        for function, call in (
            (4, lambda link: link.read_input_registers(126, 0, 1)),
            (16, lambda link: link.write_registers(126, 0, [1])),
        ):
            with self.subTest(function=function), SerialHarness(frame(bytes([126, function | 128, 2]))) as serial:
                with self.assertRaisesRegex(OSError, "exception 0x02"):
                    call(serial.link)
                self.assertEqual(len(serial.writes), 1)

    def test_unit_function_and_byte_count_rejected(self):
        for payload, message in (
            (bytes.fromhex("7f 04 02 00 01"), "unit/function"),
            (bytes.fromhex("7e 03 02 00 01"), "unit/function"),
            (bytes.fromhex("7e 04 04 00 01 00 02"), "byte count"),
        ):
            with self.subTest(payload=payload), SerialHarness(responses=[[frame(payload)]] * 3) as serial:
                with self.assertRaisesRegex(OSError, message):
                    serial.link.read_input_registers(126, 0, 1)

    def test_write_frame_and_fragmented_ack(self):
        ack = frame(bytes.fromhex("7e 10 00 64 00 02"))
        with SerialHarness(ack[:2], ack[2:5], ack[5:]) as serial:
            self.assertIsNone(serial.link.write_registers(126, 100, [500, 1000]))
            self.assertEqual(serial.writes, [frame(bytes.fromhex("7e 10 00 64 00 02 04 01 f4 03 e8"))])

    def test_mismatched_write_address_or_count_rejected_without_retry(self):
        for payload in ("7e 10 00 65 00 02", "7e 10 00 64 00 01"):
            with self.subTest(payload=payload), SerialHarness(frame(bytes.fromhex(payload))) as serial:
                with self.assertRaisesRegex(OSError, "address/count"):
                    serial.link.write_registers(126, 100, [500, 1000])
                self.assertEqual(len(serial.writes), 1)

    def test_lost_write_ack_never_retries_command(self):
        with SerialHarness() as serial:
            with self.assertRaises(TimeoutError):
                serial.link.write_registers(126, 100, [500])
            self.assertEqual(serial.writes, [frame(bytes.fromhex("7e 10 00 64 00 01 02 01 f4"))])

    def test_partial_writes_send_only_unsent_bytes(self):
        with SerialHarness(frame(bytes.fromhex("7e 10 00 64 00 01")), write_limit=3) as serial:
            serial.link.write_registers(126, 100, [500])
            self.assertEqual(b"".join(serial.writes), frame(bytes.fromhex("7e 10 00 64 00 01 02 01 f4")))

    def test_fragments_share_one_deadline(self):
        response = frame(bytes.fromhex("7e 10 00 64 00 01"))
        with SerialHarness(*(bytes([byte]) for byte in response)) as serial:
            with patch.object(serial_rtu.time, "monotonic", side_effect=[0, .01, .04, .08, .13, .21, .21]):
                with self.assertRaises(TimeoutError):
                    serial.link.write_registers(126, 100, [500])
            self.assertEqual(len(serial.writes), 1)
            timeouts = [call.args[-1] for call in serial.selected.call_args_list]
            self.assertTrue(all(first > second for first, second in zip(timeouts, timeouts[1:])))

    def test_bounds_rejected_before_any_command(self):
        with SerialHarness() as serial:
            for arguments in ((0, 0, 1), (248, 0, 1), (126, -1, 1), (126, 65535, 2), (126, 0, 0), (126, 0, 126)):
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    serial.link.read_input_registers(*arguments)
            for values in ([], [0] * 124, [-1], [65536], [1.5]):
                with self.subTest(values=values), self.assertRaises(ValueError):
                    serial.link.write_registers(126, 0, values)
            self.assertEqual(serial.writes, [])

    def test_closed_link_rejects_request(self):
        with SerialHarness() as serial:
            serial.link.close()
            with self.assertRaisesRegex(OSError, "closed"):
                serial.link.read_input_registers(126, 0, 1)
            self.assertEqual(serial.writes, [])

    def test_maximum_register_counts_and_persistent_descriptor(self):
        read = frame(bytes([126, 4, 250]) + struct.pack(">125H", *range(125)))
        ack = frame(bytes.fromhex("7e 10 00 00 00 7b"))
        with SerialHarness(read, ack) as serial:
            self.assertEqual(serial.link.read_input_registers(126, 0, 125), list(range(125)))
            serial.link.write_registers(126, 0, list(range(123)))
            self.assertEqual(len(serial.writes[1]), 255)
            serial_rtu.os.open.assert_called_once()
            serial.closed.assert_not_called()

    def test_close_releases_descriptor_if_restoring_settings_fails(self):
        with SerialHarness() as serial:
            serial.termios.tcsetattr.side_effect = RuntimeError("adapter removed")
            serial.link.close()
            serial.closed.assert_called_once_with(42)

    def test_read_recovers_on_second_attempt_after_truncated_or_wrong_frame(self):
        for function in (3, 4):
            for first in (bytes([126, function, 2, 0]), frame(bytes([127, function, 2, 0, 99]))):
                good = frame(bytes([126, function, 2, 0, 42]))
                with self.subTest(function=function, first=first):
                    with SerialHarness(responses=[[first], [good[:1], good[1:4], good[4:]]]) as serial:
                        read = serial.link.read_holding_registers if function == 3 else serial.link.read_input_registers
                        self.assertEqual(read(126, 100, 1), [42])
                        self.assertEqual(len(serial.writes), 2)
                        self.assertEqual(serial.writes[0], serial.writes[1])
                        serial.slept.assert_called_once_with(0.01)
                        self.assertEqual(serial.termios.tcflush.call_count, 2)

    def test_read_recovers_on_third_and_final_attempt(self):
        good = frame(bytes.fromhex("7e 04 02 00 2a"))
        with SerialHarness(responses=[[], [b"\x7e"], [good]]) as serial:
            self.assertEqual(serial.link.read_input_registers(126, 100, 1), [42])
            self.assertEqual(len(serial.writes), 3)
            self.assertEqual(serial.slept.call_count, 2)

    def test_noise_and_wrong_frames_resynchronize_without_resending(self):
        wrong_unit = frame(bytes.fromhex("7f 04 02 00 63"))
        wrong_function = frame(bytes.fromhex("7e 03 02 00 63"))
        wrong_count = frame(bytes.fromhex("7e 04 04 00 63 00 63"))
        corrupt = frame(bytes.fromhex("7e 04 02 00 63"))[:-1] + b"\x00"
        good = frame(bytes.fromhex("7e 04 02 00 2a"))
        noise = b"\x00\xff\x7e\x7e" + wrong_unit + wrong_function + wrong_count + corrupt
        with SerialHarness(noise, good[:1], good[1:3], good[3:]) as serial:
            self.assertEqual(serial.link.read_input_registers(126, 100, 1), [42])
            self.assertEqual(len(serial.writes), 1)
            serial.slept.assert_not_called()

    def test_read_total_deadline_includes_retry_silence(self):
        elapsed = [0.0]

        def advance(delay):
            elapsed[0] += delay

        def select_until_timeout(readable, writable, exceptional, timeout):
            if readable:
                advance(timeout)
            return [], writable, []

        with SerialHarness() as serial:
            serial.selected.side_effect = select_until_timeout
            serial.slept.side_effect = advance
            with patch.object(serial_rtu.time, "monotonic", side_effect=lambda: elapsed[0]):
                with self.assertRaises(TimeoutError):
                    serial.link.read_input_registers(126, 100, 1)
            self.assertEqual(len(serial.writes), 3)
            self.assertAlmostEqual(elapsed[0], 0.6)

    def test_back_to_back_frames_wait_after_success_and_failed_write(self):
        ack = frame(bytes.fromhex("7e 10 00 64 00 01"))
        good = frame(bytes.fromhex("7e 04 02 00 2a"))
        with SerialHarness(responses=[[ack], [good], [], [good]]) as serial:
            sent_at = []

            def write_at(fd, data):
                sent_at.append(serial.now)
                return serial.write(fd, data)

            with patch.object(serial_rtu.os, "write", side_effect=write_at):
                serial.link.write_registers(126, 100, [42])
                self.assertEqual(serial.link.read_input_registers(126, 100, 1), [42])
                with self.assertRaises(TimeoutError):
                    serial.link.write_registers(126, 100, [42])
                self.assertEqual(serial.link.read_input_registers(126, 100, 1), [42])
            self.assertEqual(len(sent_at), 4)
            for first, second in zip(sent_at, sent_at[1:]):
                self.assertGreaterEqual(second - first + 1e-12, 0.003)
            self.assertEqual(serial.slept.call_count, 3)

    def test_inter_frame_wait_is_included_in_exchange_deadline(self):
        ack = frame(bytes.fromhex("7e 10 00 64 00 01"))
        with SerialHarness(responses=[[ack], []]) as serial:
            serial.link.write_registers(126, 100, [42])

            def select_until_timeout(readable, writable, exceptional, timeout):
                if readable:
                    serial.advance(timeout)
                return [], writable, []

            serial.selected.side_effect = select_until_timeout
            with self.assertRaises(TimeoutError):
                serial.link.write_registers(126, 100, [42])
            self.assertEqual(len(serial.writes), 2)
            self.assertAlmostEqual(serial.now, 0.2)
            serial.slept.assert_called_once_with(0.003)


if __name__ == "__main__":
    unittest.main()
