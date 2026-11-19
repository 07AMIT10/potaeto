#!/usr/bin/env python3
"""Read-only flash identity attestation for the nRF52840 app region.

The deployed Arduino SAM-BA extended 2.0 bootloader does not implement the
SAM-BA `R` (byte read) command, so a byte-for-byte dump over USB is impossible.
It does implement `Z`, which returns a CRC-16/CCITT (poly 0x1021, init 0) over
a flash range. This tool scans the board chunk by chunk and compares each CRC
with the same chunk of a local image. Every chunk must match.

A full match is an *identity attestation at 4-KiB CRC-16 granularity*, not a
byte-for-byte backup. It never sends a write, erase, or unlock command.

Protocol (`Z`):  request  b"Z%08X,%08X#"  (app-relative offset, size)
                 response b"Z%08X#" + b"\\n\\r"
The bootloader adds the 0x10000 app base internally, so offset 0 targets flash
address 0x10000. Do not add the app base or a bossac --offset yourself.

Exit codes: 0 = all chunks matched, 1 = mismatch/protocol error, 2 = usage.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import namedtuple

CHUNK_SIZE = 4096
APP_BASE = 0x10000

Row = namedtuple("Row", "offset size expected got status")


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/CCITT: poly 0x1021, init 0, no reflection, no final xor."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def checksum_command(offset: int, size: int) -> bytes:
    """Build the `Z` command. Offsets are app-relative (0 = flash 0x10000)."""
    return ("Z%08X,%08X#" % (offset, size)).encode("ascii")


def parse_checksum_reply(raw: bytes):
    """Parse b'Z00002141#\\n\\r'. Return the CRC, or None if malformed."""
    if len(raw) < 10:
        return None
    if raw[0:1] != b"Z" or raw[9:10] != b"#":
        return None
    try:
        return int(raw[1:9], 16)
    except ValueError:
        return None


def assert_safe_image_name(path) -> None:
    """Refuse the bootloader-containing image; it must never be an input."""
    if "with_bootloader" in str(path):
        raise ValueError("refusing a with_bootloader image: %s" % path)


def read_reply(port, timeout_s: float) -> bytes:
    """Read until the terminating '#' or the deadline, whichever comes first."""
    deadline = time.monotonic() + timeout_s
    reply = b""
    while time.monotonic() < deadline and not reply.endswith(b"#"):
        byte = port.read(1)
        if not byte:
            continue
        reply += byte
    return reply


def scan(port, image: bytes, offset: int = 0, chunk_size: int = CHUNK_SIZE,
         timeout_s: float = 2.0, log=print):
    """Scan `image[offset:]` on the board. Returns (rows, mismatches, errors)."""
    rows = []
    mismatches = 0
    errors = 0
    starts = range(offset, len(image), chunk_size)

    for start in starts:
        chunk = image[start:start + chunk_size]
        expected = crc16_ccitt(chunk)
        port.reset_input_buffer()
        port.write(checksum_command(start, len(chunk)))
        reply = read_reply(port, timeout_s)
        got = parse_checksum_reply(reply)

        if got is None:
            errors += 1
            status = "ERROR"
        elif got == expected:
            status = "OK"
        else:
            mismatches += 1
            status = "MISMATCH"

        row = Row(start, len(chunk), expected, got, status)
        rows.append(row)
        if log is not None:
            got_text = "----" if got is None else "%04x" % got
            log("%08x %5d exp=%04x got=%s %s" %
                (start, len(chunk), expected, got_text, status))

    return rows, mismatches, errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Z (CRC-16) flash identity scan against a local image.",
    )
    parser.add_argument("--port", required=True, help="serial port, e.g. /dev/ttyACM0")
    parser.add_argument("--image", required=True, help="local app image (.bin)")
    parser.add_argument("--offset", type=lambda s: int(s, 0), default=0,
                        help="app-relative start offset in bytes (default: 0)")
    parser.add_argument("--chunk-size", type=int, default=CHUNK_SIZE,
                        help="chunk size in bytes (default: 4096)")
    parser.add_argument("--baud", type=int, default=921600, help="default: 921600")
    parser.add_argument("--timeout", type=float, default=2.0,
                        help="per-chunk reply timeout in seconds (default: 2.0)")
    parser.add_argument("--quiet", action="store_true",
                        help="print only the summary line")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    try:
        assert_safe_image_name(args.image)
    except ValueError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2

    if args.chunk_size <= 0 or args.chunk_size % 4 != 0:
        print("ERROR: --chunk-size must be a positive multiple of 4", file=sys.stderr)
        return 2

    try:
        with open(args.image, "rb") as handle:
            image = handle.read()
    except OSError as exc:
        print("ERROR: cannot read image: %s" % exc, file=sys.stderr)
        return 2

    if not image:
        print("ERROR: image is empty", file=sys.stderr)
        return 2
    if args.offset < 0 or args.offset >= len(image):
        print("ERROR: --offset %d is outside the image (%d bytes)" %
              (args.offset, len(image)), file=sys.stderr)
        return 2
    if args.offset % args.chunk_size != 0:
        print("ERROR: --offset must be a multiple of --chunk-size", file=sys.stderr)
        return 2

    chunks = len(range(args.offset, len(image), args.chunk_size))
    if not args.quiet:
        print("image=%s size=%d chunks=%d offset=0x%x app_base=0x%x" %
              (args.image, len(image), chunks, args.offset, APP_BASE))
        print("note: CRC-16 identity attestation, not a byte-for-byte backup")

    try:
        import serial  # imported here so host tests need no pyserial
    except ImportError:
        print("ERROR: pyserial is required (python3 -m pip install pyserial)",
              file=sys.stderr)
        return 2

    try:
        port = serial.Serial(args.port, args.baud, timeout=args.timeout)
    except Exception as exc:  # serial.SerialException and friends
        print("ERROR: cannot open %s: %s" % (args.port, exc), file=sys.stderr)
        return 2

    try:
        log = None if args.quiet else print
        rows, mismatches, errors = scan(port, image, args.offset,
                                        args.chunk_size, args.timeout, log)
    finally:
        port.close()

    ok = sum(1 for row in rows if row.status == "OK")
    result = "OK" if mismatches == 0 and errors == 0 else "FAIL"
    print("SUMMARY chunks=%d ok=%d mismatch=%d error=%d result=%s" %
          (len(rows), ok, mismatches, errors, result))
    return 0 if result == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
