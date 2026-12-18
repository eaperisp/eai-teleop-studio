"""Small POSIX Modbus RTU link for serial adapters requiring accumulated reads."""

from __future__ import annotations

from copy import deepcopy
import math
import os
import select
import struct
import threading
import time


def _crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


class _ModbusException(OSError):
    """A valid device exception is final, rather than a corrupt response to retry."""


class SerialRTU:
    def __init__(self, port: str, baudrate: int = 460800, timeout: float = 0.2) -> None:
        import fcntl
        import termios  # POSIX only; importing this module remains safe on Windows.

        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        speed = getattr(termios, f"B{baudrate}", None)
        if speed is None:
            raise ValueError(f"Unsupported serial baudrate: {baudrate}")
        self._termios = termios
        self._fcntl = fcntl
        self._exclusive = False
        self._timeout = timeout
        self._lock = threading.RLock()
        self._next_exchange_at = 0.0
        self._original = None
        self._fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            # flock covers cooperating open races; TIOCEXCL also blocks later
            # opens by applications which do not participate in advisory locking.
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(self._fd, termios.TIOCEXCL)
            self._exclusive = True
            self._original = termios.tcgetattr(self._fd)
            settings = self._original[:]
            settings[6] = settings[6][:]
            settings[0] = settings[1] = settings[3] = 0
            settings[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            settings[4] = settings[5] = speed
            settings[6][termios.VMIN] = settings[6][termios.VTIME] = 0
            termios.tcsetattr(self._fd, termios.TCSANOW, settings)
            # Capture the kernel's canonical form (speed bits and cc types can
            # differ from the list passed to tcsetattr).
            self._expected = deepcopy(termios.tcgetattr(self._fd))
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
            if fd is None:
                return
            try:
                if self._original is not None:
                    self._termios.tcsetattr(fd, self._termios.TCSANOW, self._original)
            except Exception:  # Restoring settings is best effort after USB removal.
                pass
            try:
                if self._exclusive:
                    self._exclusive = False
                    self._fcntl.ioctl(fd, self._termios.TIOCNXCL)
            except OSError:
                pass
            finally:
                # Closing releases flock, including after any partial setup failure.
                os.close(fd)

    @staticmethod
    def _validate(slave: int, address: int, count: int, maximum: int) -> None:
        if not isinstance(slave, int) or not 1 <= slave <= 247:
            raise ValueError("slave must be between 1 and 247")
        if not isinstance(count, int) or not 1 <= count <= maximum:
            raise ValueError(f"register count must be between 1 and {maximum}")
        if not isinstance(address, int) or not 0 <= address <= 65536 - count:
            raise ValueError("register address range exceeds 0..65535")

    def read_input_registers(self, slave: int, address: int, count: int) -> list[int]:
        return self._read_registers(slave, 4, address, count)

    def read_holding_registers(self, slave: int, address: int, count: int) -> list[int]:
        return self._read_registers(slave, 3, address, count)

    def _read_registers(self, slave: int, function: int, address: int, count: int) -> list[int]:
        self._validate(slave, address, count, 125)
        with self._lock:
            budget_deadline = time.monotonic() + 3 * self._timeout
            for attempt in range(3):
                try:
                    response = self._exchange(
                        slave, function, struct.pack(">HH", address, count), count, budget_deadline
                    )
                    return list(struct.unpack(f">{count}H", response[3:-2]))
                except _ModbusException:
                    raise
                except OSError:
                    remaining = budget_deadline - time.monotonic()
                    if attempt == 2 or self._fd is None or remaining <= 0:
                        raise
                    # Let delayed USB fragments arrive before the next input flush.
                    time.sleep(min(0.01, remaining))

    def write_registers(self, slave: int, address: int, values: list[int]) -> None:
        values = list(values)
        self._validate(slave, address, len(values), 123)
        if any(not isinstance(value, int) or not 0 <= value <= 65535 for value in values):
            raise ValueError("register values must be integers between 0 and 65535")
        echo = struct.pack(">HH", address, len(values))
        payload = echo + bytes([2 * len(values)]) + struct.pack(f">{len(values)}H", *values)
        response = self._exchange(slave, 16, payload)
        if response[2:6] != echo:
            raise OSError("Modbus write acknowledgement address/count mismatch")

    def _wait(self, fd: int, deadline: float, writing: bool = False) -> None:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Modbus RTU response deadline exceeded")
            try:
                readable, writable, _ = select.select(
                    [] if writing else [fd], [fd] if writing else [], [], remaining
                )
            except InterruptedError:
                continue
            if not (writable if writing else readable):
                raise TimeoutError("Modbus RTU response deadline exceeded")
            return

    def _read(self, fd: int, count: int, deadline: float) -> bytes:
        data = bytearray()
        while len(data) < count:
            self._wait(fd, deadline)
            try:
                chunk = os.read(fd, count - len(data))
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                raise OSError("Modbus serial port closed during response")
            data.extend(chunk)
        return bytes(data)

    def _read_frame(self, fd: int, slave: int, function: int, count: int, deadline: float) -> bytes:
        data = bytearray()
        discarded = set()
        while True:
            length = 3
            while len(data) >= 3:
                if data[0] != slave or data[1] not in (function, function | 0x80):
                    discarded.add("unit/function mismatch")
                elif not data[1] & 0x80 and function in (3, 4) and data[2] != 2 * count:
                    discarded.add("byte count mismatch")
                else:
                    length = 5 if data[1] & 0x80 else (5 + 2 * count if function in (3, 4) else 8)
                    if len(data) < length:
                        break
                    response = bytes(data[:length])
                    if _crc16(response[:-2]) == struct.unpack("<H", response[-2:])[0]:
                        if data[1] & 0x80:
                            raise _ModbusException(f"Modbus exception 0x{data[2]:02x}")
                        return response
                    discarded.add("CRC mismatch")
                del data[0]
                length = 3
            try:
                data.extend(self._read(fd, length - len(data), deadline))
            except TimeoutError as exc:
                detail = f"; discarded {', '.join(sorted(discarded))}" if discarded else ""
                raise TimeoutError(f"Modbus RTU response deadline exceeded{detail}") from exc

    def _exchange(
        self, slave: int, function: int, payload: bytes, count: int = 0,
        budget_deadline: float = math.inf,
    ) -> bytes:
        with self._lock:
            fd = self._fd
            if fd is None:
                raise OSError("Modbus serial port is closed")
            request = bytes([slave, function]) + payload
            request += struct.pack("<H", _crc16(request))
            now = time.monotonic()
            deadline = min(now + self._timeout, budget_deadline)
            try:
                quiet = self._next_exchange_at - now
                if quiet > 0:
                    if now + quiet >= deadline:
                        raise TimeoutError("Modbus RTU deadline cannot fit inter-frame silence")
                    time.sleep(quiet)
                # A privileged boot-time probe can change host tty settings even
                # while we hold TIOCEXCL. Repair drift before sending any frame.
                if self._termios.tcgetattr(fd) != self._expected:
                    self._termios.tcsetattr(fd, self._termios.TCSANOW, deepcopy(self._expected))
                    if self._termios.tcgetattr(fd) != self._expected:
                        raise OSError("Modbus serial settings did not restore correctly")
                self._termios.tcflush(fd, self._termios.TCIFLUSH)
                sent = 0
                while sent < len(request):
                    self._wait(fd, deadline, writing=True)
                    try:
                        written = os.write(fd, request[sent:])
                    except (BlockingIOError, InterruptedError):
                        continue
                    if written <= 0:
                        raise OSError("Modbus serial write made no progress")
                    sent += written
                return self._read_frame(fd, slave, function, count, deadline)
            finally:
                # Modbus Serial Line V1.02 recommends t3.5=1.75ms above 19200 baud.
                # Keep a conservative 3ms gap even after failed or write exchanges.
                self._next_exchange_at = time.monotonic() + 0.003
