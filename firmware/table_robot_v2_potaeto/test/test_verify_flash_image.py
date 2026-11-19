"""Host tests for scripts/verify-flash-image.py (no board, mocked serial port)."""

import importlib.util
import pathlib
import re

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "verify-flash-image.py"

_spec = importlib.util.spec_from_file_location("verify_flash_image", SCRIPT)
vfi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vfi)


class FakePort:
    """Minimal pyserial stand-in that answers Z commands from a local image."""

    def __init__(self, image, corrupt_offsets=(), silent_offsets=()):
        self.image = image
        self.corrupt = set(corrupt_offsets)
        self.silent = set(silent_offsets)
        self.commands = []
        self._buf = b""

    def reset_input_buffer(self):
        self._buf = b""

    def write(self, data):
        command = data.decode("ascii")
        self.commands.append(command)
        match = re.fullmatch(r"Z([0-9A-F]{8}),([0-9A-F]{8})#", command)
        assert match, "unexpected command: %r" % command
        offset, size = int(match.group(1), 16), int(match.group(2), 16)
        if offset in self.silent:
            return
        crc = vfi.crc16_ccitt(self.image[offset:offset + size])
        if offset in self.corrupt:
            crc ^= 0xFFFF
        self._buf += ("Z%08X#\n\r" % crc).encode("ascii")

    def read(self, size):
        out, self._buf = self._buf[:size], self._buf[size:]
        return out

    def close(self):
        pass


def test_crc16_known_values():
    assert vfi.crc16_ccitt(b"") == 0x0000
    assert vfi.crc16_ccitt(b"123456789") == 0x31C3


def test_command_format_is_app_relative():
    assert vfi.checksum_command(0, 4096) == b"Z00000000,00001000#"
    assert vfi.checksum_command(0x59000, 0xAC0) == b"Z00059000,00000AC0#"


def test_parse_checksum_reply():
    assert vfi.parse_checksum_reply(b"Z00002141#\n\r") == 0x2141
    assert vfi.parse_checksum_reply(b"Z00002141#") == 0x2141
    assert vfi.parse_checksum_reply(b"Z0000214") is None
    assert vfi.parse_checksum_reply(b"Z0000214G#\n\r") is None
    assert vfi.parse_checksum_reply(b"") is None


def test_scan_all_chunks_match():
    image = bytes(range(256)) * 32  # 8192 bytes -> 2 chunks
    port = FakePort(image)

    rows, mismatches, errors = vfi.scan(port, image, log=None)

    assert mismatches == 0 and errors == 0
    assert [row.status for row in rows] == ["OK", "OK"]
    assert port.commands == [
        "Z00000000,00001000#",
        "Z00001000,00001000#",
    ]


def test_scan_last_chunk_is_partial():
    image = bytes(4096 + 100)
    port = FakePort(image)

    rows, mismatches, errors = vfi.scan(port, image, log=None)

    assert mismatches == 0 and errors == 0
    assert rows[-1].size == 100
    assert port.commands[-1].endswith(",00000064#")


def test_scan_detects_mismatch():
    image = bytes(4096 * 3)
    port = FakePort(image, corrupt_offsets={4096})

    rows, mismatches, errors = vfi.scan(port, image, log=None)

    assert mismatches == 1 and errors == 0
    assert [row.status for row in rows] == ["OK", "MISMATCH", "OK"]
    assert rows[1].got != rows[1].expected


def test_scan_silent_chunk_is_error_not_match():
    image = bytes(4096 * 2)
    port = FakePort(image, silent_offsets={4096})

    rows, mismatches, errors = vfi.scan(port, image, timeout_s=0.01, log=None)

    assert mismatches == 0 and errors == 1
    assert rows[-1].status == "ERROR"
    assert rows[-1].got is None


def test_scan_respects_offset():
    image = bytes(4096 * 4)
    port = FakePort(image)

    rows, mismatches, errors = vfi.scan(port, image, offset=4096, log=None)

    assert mismatches == 0 and errors == 0
    assert [row.offset for row in rows] == [4096, 8192, 12288]
    assert port.commands[0] == "Z00001000,00001000#"


def test_with_bootloader_image_is_refused():
    with pytest.raises(ValueError):
        vfi.assert_safe_image_name("table_robot_v2.ino.with_bootloader.bin")
    vfi.assert_safe_image_name("table_robot_v2_potaeto.ino.bin")


def test_main_requires_port_and_image(capsys):
    with pytest.raises(SystemExit) as excinfo:
        vfi.main([])
    assert excinfo.value.code == 2
    capsys.readouterr()


def test_main_refuses_with_bootloader_before_opening_serial(tmp_path, capsys):
    image = tmp_path / "app.ino.with_bootloader.bin"
    image.write_bytes(b"\0" * 16)

    code = vfi.main(["--port", "/dev/does-not-exist", "--image", str(image)])

    assert code == 2
    assert "with_bootloader" in capsys.readouterr().err
