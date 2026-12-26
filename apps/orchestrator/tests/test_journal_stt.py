"""Tests for word-timestamp STT (``WhisperStt.transcribe_with_timestamps``).

Uses a fake whisper-cli binary (a small Python script) emitting canned
whisper.cpp JSON for a canned WAV. The fake exits non-zero unless a JSON
output flag (``-oj``/``-ojf``) is passed, mirroring the real binary.

Host probe note (2026-12-13): no ``whisper-cli`` was reachable on the dev
host (``shutil.which`` empty, ``~/potaeto/bin/whisper-cli`` absent), so the
flag is implemented against whisper.cpp documented JSON output and is
unverified on-host. See the comment on ``transcribe_with_timestamps``.
"""

from __future__ import annotations

import json
import os
import struct
import wave
from pathlib import Path

import pytest

from app.modules.voice.stt import WhisperStt, _extract_timestamped_words

FAKE_WHISPER = r"""
import json
import os
import sys

argv = sys.argv[1:]
argv_log = os.environ.get("FAKE_WHISPER_ARGV_FILE")
if argv_log:
    with open(argv_log, "w", encoding="utf-8") as fh:
        json.dump(argv, fh)
if os.environ.get("FAKE_WHISPER_FAIL"):
    print("fake whisper boom", file=sys.stderr)
    sys.exit(3)
inp = argv[argv.index("-f") + 1]
if "-otxt" in argv:
    with open(inp + ".txt", "w", encoding="utf-8") as fh:
        fh.write("hello legacy world")
    sys.exit(0)
if "-oj" not in argv and "-ojf" not in argv:
    print("missing JSON output flag", file=sys.stderr)
    sys.exit(2)
mode = os.environ.get("FAKE_WHISPER_MODE", "full")
if mode == "segment":
    payload = {
        "transcription": [
            {
                "timestamps": {"from": "00:00:00,000", "to": "00:00:02,000"},
                "offsets": {"from": 0, "to": 2000},
                "text": " hello brave world",
            }
        ]
    }
else:
    payload = {
        "transcription": [
            {
                "timestamps": {"from": "00:00:00,000", "to": "00:00:01,800"},
                "offsets": {"from": 0, "to": 1800},
                "text": " hello brave world",
                "tokens": [
                    {
                        "timestamps": {"from": "00:00:00,000", "to": "00:00:00,500"},
                        "offsets": {"from": 0, "to": 500},
                        "text": " hello",
                    },
                    {
                        "timestamps": {"from": "00:00:00,500", "to": "00:00:01,100"},
                        "offsets": {"from": 500, "to": 1100},
                        "text": " brave",
                    },
                    {
                        "timestamps": {"from": "00:00:01,100", "to": "00:00:01,800"},
                        "offsets": {"from": 1100, "to": 1800},
                        "text": " world",
                    },
                ],
            }
        ]
    }
with open(inp + ".json", "w", encoding="utf-8") as fh:
    fh.write(json.dumps(payload))
"""


def _create_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        n_frames = 16000
        samples = [int(1000 * (i % 10)) for i in range(n_frames)]
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


@pytest.fixture()
def fake_whisper(tmp_path: Path) -> str:
    script = tmp_path / "fake-whisper-cli"
    script.write_text(f"#!{os.sys.executable}\n{FAKE_WHISPER}", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def test_transcribe_with_timestamps_parses_sorted_words(
    tmp_path: Path, fake_whisper: str
) -> None:
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)

    words = stt.transcribe_with_timestamps(str(wav))

    assert words == [
        {"start": 0.0, "end": 0.5, "text": "hello"},
        {"start": 0.5, "end": 1.1, "text": "brave"},
        {"start": 1.1, "end": 1.8, "text": "world"},
    ]
    assert [w["start"] for w in words] == sorted(w["start"] for w in words)


def test_transcribe_with_timestamps_segment_fallback_splits_words(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WHISPER_MODE", "segment")
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)

    words = stt.transcribe_with_timestamps(str(wav))

    assert [w["text"] for w in words] == ["hello", "brave", "world"]
    assert words[0]["start"] == pytest.approx(0.0)
    assert words[0]["start"] < words[1]["start"] < words[2]["start"]
    assert words[-1]["end"] == pytest.approx(2.0)


def test_transcribe_with_timestamps_missing_file_raises(
    tmp_path: Path, fake_whisper: str
) -> None:
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)
    with pytest.raises(FileNotFoundError):
        stt.transcribe_with_timestamps(str(tmp_path / "does_not_exist.wav"))


def test_transcribe_with_timestamps_whisper_failure_raises(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WHISPER_FAIL", "1")
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)
    with pytest.raises(RuntimeError):
        stt.transcribe_with_timestamps(str(wav))


def test_extract_timestamped_words_drops_markers_and_strips_sentencepiece() -> None:
    """``-ojf`` tokens: timestamp/special markers drop, ``▁`` prefixes strip.

    Fabricated prod-shaped token list (Finding 2): ``[_TT_<n>]`` markers and
    other entirely-bracketed tokens must not leak in as words, sentencepiece
    ``▁`` prefixes come off real words, and empty-after-strip tokens drop.
    Punctuation fragments are not markers and are kept.
    """

    def tok(text: str, start_ms: int, end_ms: int) -> dict:
        return {
            "timestamps": {
                "from": f"00:00:{start_ms // 1000:02d},{start_ms % 1000:03d}",
                "to": f"00:00:{end_ms // 1000:02d},{end_ms % 1000:03d}",
            },
            "offsets": {"from": start_ms, "to": end_ms},
            "text": text,
        }

    payload = {
        "transcription": [
            {
                "offsets": {"from": 0, "to": 2000},
                "text": " The quick, brown fox",
                "tokens": [
                    tok("[_TT_12]", 0, 100),
                    tok("▁The", 100, 300),
                    tok("[_TT_345]", 300, 400),
                    tok("▁quick", 400, 700),
                    tok(",", 700, 750),
                    tok("[Music]", 750, 900),
                    tok(" [_TT_9] ", 900, 1000),
                    tok("▁brown", 1000, 1300),
                    tok("▁", 1300, 1400),
                    tok("[_BEG_]", 1400, 1500),
                    tok("▁fox.", 1500, 1800),
                ],
            }
        ]
    }

    words = _extract_timestamped_words(payload)

    assert [w["text"] for w in words] == ["The", "quick", ",", "brown", "fox."]


def _read_argv_log(path: Path) -> list[str]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_transcribe_legacy_behaviour_unchanged(tmp_path: Path, fake_whisper: str) -> None:
    """Legacy ``transcribe() -> str`` still reads the ``-otxt`` output."""
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)
    assert stt.transcribe(str(wav)) == "hello legacy world"


def test_whisper_threads_default_leaves_flag_out(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POTAETO_WHISPER_THREADS", raising=False)
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_WHISPER_ARGV_FILE", str(argv_file))
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)

    assert stt.threads is None
    stt.transcribe_with_timestamps(str(wav))
    assert "-t" not in _read_argv_log(argv_file)


def test_whisper_threads_explicit_passes_t_flag(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POTAETO_WHISPER_THREADS", raising=False)
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_WHISPER_ARGV_FILE", str(argv_file))
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper, threads=2)

    stt.transcribe_with_timestamps(str(wav))
    argv = _read_argv_log(argv_file)
    assert argv[argv.index("-t") + 1] == "2"

    stt.transcribe(str(wav))
    argv = _read_argv_log(argv_file)
    assert argv[argv.index("-t") + 1] == "2"


def test_whisper_threads_env_applies_when_no_explicit_value(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POTAETO_WHISPER_THREADS", " 3 ")
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("FAKE_WHISPER_ARGV_FILE", str(argv_file))
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)

    assert stt.threads == 3
    stt.transcribe(str(wav))
    argv = _read_argv_log(argv_file)
    assert argv[argv.index("-t") + 1] == "3"


def test_whisper_threads_explicit_overrides_env(
    monkeypatch: pytest.MonkeyPatch, fake_whisper: str
) -> None:
    monkeypatch.setenv("POTAETO_WHISPER_THREADS", "3")
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper, threads=1)
    assert stt.threads == 1


@pytest.mark.parametrize("raw", ["", "abc", "0", "-2", "2.5"])
def test_whisper_threads_invalid_values_ignored(
    raw: str, monkeypatch: pytest.MonkeyPatch, fake_whisper: str
) -> None:
    monkeypatch.setenv("POTAETO_WHISPER_THREADS", raw)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=fake_whisper)
    assert stt.threads is None


def test_transcribe_strict_raises_on_whisper_failure(
    tmp_path: Path, fake_whisper: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_WHISPER_FAIL", "1")
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(
        model_path="dummy.bin", whisper_bin=fake_whisper, fallback_text="fallback"
    )
    # Default mode preserves legacy fallback behaviour.
    assert stt.transcribe(str(wav)) == "fallback"
    with pytest.raises(RuntimeError, match="whisper-cli failed"):
        stt.transcribe(str(wav), raise_on_error=True)


def test_transcribe_strict_raises_when_binary_missing(tmp_path: Path) -> None:
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(
        model_path="dummy.bin",
        whisper_bin=str(tmp_path / "missing-whisper-cli"),
        fallback_text="fallback",
    )
    assert stt.transcribe(str(wav)) == "fallback"
    with pytest.raises(RuntimeError, match="whisper-cli failed"):
        stt.transcribe(str(wav), raise_on_error=True)


def test_transcribe_strict_timeout_env_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "slow-whisper-cli"
    script.write_text(
        f"#!{os.sys.executable}\nimport time\ntime.sleep(5)\n", encoding="utf-8"
    )
    script.chmod(0o755)
    monkeypatch.setenv("POTAETO_WHISPER_TIMEOUT_S", "0.2")
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=str(script))
    assert stt.timeout_s == pytest.approx(0.2)
    with pytest.raises(RuntimeError, match="timed out"):
        stt.transcribe(str(wav), raise_on_error=True)


def test_transcribe_strict_silence_returns_empty_string(tmp_path: Path) -> None:
    script = tmp_path / "silent-whisper-cli"
    script.write_text(
        f"#!{os.sys.executable}\n"
        "import sys\n"
        "argv = sys.argv[1:]\n"
        "inp = argv[argv.index('-f') + 1]\n"
        "open(inp + '.txt', 'w', encoding='utf-8').write('   ')\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    wav = tmp_path / "canned.wav"
    _create_wav(wav)
    stt = WhisperStt(model_path="dummy.bin", whisper_bin=str(script))
    assert stt.transcribe(str(wav), raise_on_error=True) == ""
