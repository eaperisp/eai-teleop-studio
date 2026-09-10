#!/usr/bin/env python3
"""Probe Inspire DFX serial IDs with read-only position requests."""

from __future__ import annotations

import argparse
import os
import select
import time


def checksum(frame: bytes | bytearray) -> int:
    return sum(frame[2:-1]) & 0xFF


def position_request(device_id: int) -> bytes:
    frame = bytearray((0xEB, 0x90, device_id, 0x04, 0x11, 0x0A, 0x06, 0x0C, 0x00))
    frame[-1] = checksum(frame)
    return bytes(frame)


def configure_port(fd: int) -> None:
    import termios

    attributes = termios.tcgetattr(fd)
    attributes[0] = 0
    attributes[1] = 0
    attributes[2] = termios.B115200 | termios.CS8 | termios.CREAD | termios.CLOCAL
    attributes[3] = 0
    attributes[4] = termios.B115200
    attributes[5] = termios.B115200
    attributes[6][termios.VMIN] = 0
    attributes[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attributes)
    termios.tcflush(fd, termios.TCIOFLUSH)


def read_response(fd: int, timeout: float) -> bytes:
    deadline = time.monotonic() + timeout
    response = bytearray()
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        readable, _, _ = select.select((fd,), (), (), max(remaining, 0.0))
        if not readable:
            break
        chunk = os.read(fd, 256)
        if not chunk:
            break
        response.extend(chunk)
        if len(response) >= 20:
            break
    return bytes(response)


def decode_position(frame: bytes) -> list[float] | None:
    start = frame.find(b"\xEB\x90")
    if start < 0 or len(frame) - start < 20:
        return None
    response = frame[start : start + 20]
    if response[-1] != checksum(response):
        return None
    return [
        int.from_bytes(response[offset : offset + 2], "little") / 1000.0
        for offset in range(7, 19, 2)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="Serial device, preferably /dev/serial/by-id/... ")
    parser.add_argument("--start-id", type=int, default=0)
    parser.add_argument("--end-id", type=int, default=247)
    parser.add_argument("--timeout-ms", type=float, default=20.0)
    parser.add_argument(
        "--show-invalid",
        action="store_true",
        help="Print non-empty responses that fail frame or checksum validation.",
    )
    args = parser.parse_args()

    import termios

    if not 0 <= args.start_id <= args.end_id <= 247:
        parser.error("ID range must satisfy 0 <= start-id <= end-id <= 247")

    fd = os.open(args.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    found = 0
    try:
        configure_port(fd)
        for device_id in range(args.start_id, args.end_id + 1):
            termios.tcflush(fd, termios.TCIFLUSH)
            os.write(fd, position_request(device_id))
            response = read_response(fd, args.timeout_ms / 1000.0)
            positions = decode_position(response)
            if positions is None:
                if response and args.show_invalid:
                    print(f"ID {device_id}: invalid raw={response.hex(' ')}")
                continue
            found += 1
            formatted = ", ".join(f"{value:.3f}" for value in positions)
            print(f"ID {device_id}: position=[{formatted}] raw={response.hex(' ')}")
    finally:
        os.close(fd)

    if not found:
        print(f"No valid Inspire DFX response on {args.port} for IDs {args.start_id}..{args.end_id}.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
