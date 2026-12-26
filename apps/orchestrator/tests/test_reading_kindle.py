"""Kindle sidecar parsing/patching and annotation payloads."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from app.modules.library.reading.kindle import (
    make_sample_sidecar,
    parse_annotation,
    patch_annotation,
    patch_azw3f,
    patch_payload,
    read_annotation,
    read_annotation_bytes,
    read_azw3f,
    read_azw3f_bytes,
)
from app.modules.library.reading.text import Paragraph, TextChapter, TextMap

TS = 1_800_000_000_000


def _text_map(*, bytes_space: bool = True) -> TextMap:
    chapters = []
    for no in (1, 2, 3):
        start = (no - 1) * 100
        chapters.append(
            TextChapter(
                chapter_no=no,
                title=f"Chapter {no}",
                level=2,
                narrated=True,
                start_char=start,
                end_char=start + 100,
                start_byte=start if bytes_space else None,
                end_byte=start + 100 if bytes_space else None,
                book_chapter_no=no,
                paragraphs=[
                    Paragraph(
                        start_char=start,
                        start_byte=start if bytes_space else None,
                        text=f"Paragraph {no}.1",
                    ),
                    Paragraph(
                        start_char=start + 50,
                        start_byte=start + 50 if bytes_space else None,
                        text=f"Paragraph {no}.2",
                    ),
                ],
            )
        )
    return TextMap(
        work_id="w1",
        format="azw3" if bytes_space else "epub",
        title="Example",
        total_chars=300,
        total_bytes=300 if bytes_space else 0,
        chapters=chapters,
    )


def _annotation() -> str:
    return (
        '-860787685={"annotationData":{"readingStartPosition":"1390"},'
        '"modificationDate":"2026-11-18T18:49:12Z",'
        '"contentReference":{"format":"Mobi8","guid":"Example:ABC",'
        '"asin":"B000000000","type":"EBOK","version":0},'
        '"action":"Create","position":{"pos":1390,"state":"00010ac3",'
        '"begin":1390},"type":"LastPositionReadAnnotation"}'
    )


@pytest.mark.parametrize("start,target", [(999, 12345), (9999, 123456), (10000, 999)])
def test_sidecar_patch_is_variable_length_safe(start: int, target: int) -> None:
    original = make_sample_sidecar(start, timestamp_ms=TS - 1000)
    patched = patch_azw3f(original, target, timestamp_ms=TS)

    parsed = read_azw3f_bytes(patched)
    assert parsed["lpr"] == target
    assert parsed["fpr"] == target
    assert parsed["lpr_time_ms"] == TS
    assert parsed["page_history"][-1]["position"] == target
    assert parsed["page_history"][-1]["time_ms"] == TS
    assert len(patched) - len(original) == (
        len(str(target)) - len(str(start))
    ) * 3


def test_sidecar_patch_is_idempotent_with_a_fixed_timestamp() -> None:
    original = make_sample_sidecar(500, timestamp_ms=TS - 100)
    first = patch_azw3f(original, 25000, timestamp_ms=TS)
    second = patch_azw3f(first, 25000, timestamp_ms=TS)
    assert first == second


def test_sidecar_patch_updates_latest_record_by_timestamp() -> None:
    original = make_sample_sidecar(
        100,
        timestamp_ms=TS,
        page_history=[(100, TS - 300), (200, TS - 100), (150, TS - 200)],
    )
    patched = patch_azw3f(original, 300, timestamp_ms=TS)
    history = read_azw3f_bytes(patched)["page_history"]
    assert [item["position"] for item in history] == [100, 300, 150]
    assert [item["time_ms"] for item in history] == [TS - 300, TS, TS - 200]


def test_sidecar_read_reports_positions_and_history(tmp_path: Path) -> None:
    path = tmp_path / "book.azw3f"
    path.write_bytes(make_sample_sidecar(1234, timestamp_ms=TS))
    parsed = read_azw3f(path)
    assert parsed["lpr"] == 1234
    assert parsed["fpr"] == 1234
    assert parsed["lpr_time_ms"] == TS
    assert len(parsed["page_history"]) == 2


def test_sidecar_rejects_a_non_krds_file() -> None:
    with pytest.raises(ValueError, match="reader data store"):
        read_azw3f_bytes(b"not a sidecar")
    with pytest.raises(ValueError):
        patch_azw3f(b"not a sidecar", 1)


def test_annotation_patch_preserves_prefix_and_updates_position() -> None:
    text = _annotation()
    patched = patch_annotation(text, 15556, timestamp="2026-11-23T00:00:00Z")
    prefix, payload = patched.split("=", 1)
    assert prefix == "-860787685"
    parsed = json.loads(payload)
    assert parsed["position"]["pos"] == 15556
    assert parsed["position"]["begin"] == 15556
    assert parsed["modificationDate"] == "2026-11-23T00:00:00Z"
    assert parsed["contentReference"]["guid"] == "Example:ABC"


def test_annotation_patch_accepts_a_dict() -> None:
    payload = json.loads(_annotation().split("=", 1)[1])
    patched = patch_annotation(payload, 42, timestamp="2026-11-23T00:00:00Z")
    parsed = json.loads(patched)
    assert parsed["position"]["pos"] == 42
    assert parsed["position"]["begin"] == 42


def test_annotation_read_handles_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "annotation_1"
    path.write_bytes(b"\xef\xbb\xbf" + _annotation().encode("utf-8"))
    parsed = read_annotation(path)
    assert parsed["position"]["pos"] == 1390
    assert read_annotation_bytes(path.read_bytes())["type"] == (
        "LastPositionReadAnnotation"
    )


def _annotation_record(prefix: str, pos: int, stamp: str) -> str:
    payload = {
        "annotationData": {"readingStartPosition": "6299"},
        "modificationDate": stamp,
        "contentReference": {
            "format": "Mobi8",
            "guid": "CR!EXAMPLE:A5BEF812",
            "asin": "B00ICN066A",
            "type": "EBOK",
            "version": 0,
        },
        "action": "Create",
        "position": {"pos": pos, "state": "00003a02", "begin": pos},
        "type": "LastPositionReadAnnotation",
    }
    return f"{prefix}={json.dumps(payload, separators=(',', ':'))}"


def _multi_annotation() -> str:
    return (
        _annotation_record("-925407530", 1390, "2026-11-18T18:49:12Z")
        + "\n"
        + _annotation_record("-925407531", 14850, "2026-11-23T16:35:54Z")
        + "\n"
    )


def test_annotation_read_uses_newest_of_multiple_records() -> None:
    parsed = read_annotation_bytes(_multi_annotation().encode("utf-8"))
    assert parsed["position"]["pos"] == 14850
    assert parsed["modificationDate"] == "2026-11-23T16:35:54Z"
    assert parse_annotation(_multi_annotation())["position"]["pos"] == 14850


def test_annotation_patch_uses_only_the_newest_record() -> None:
    patched = patch_annotation(
        _multi_annotation(), 20000, timestamp="2026-11-23T22:00:00Z"
    )
    assert patched.endswith("\n")
    assert patched.count("\n") == 1
    prefix, payload = patched.strip().split("=", 1)
    assert prefix == "-925407531"
    parsed = json.loads(payload)
    assert parsed["position"]["pos"] == 20000
    assert parsed["position"]["begin"] == 20000


def test_payload_round_trips_sidecar_and_annotation() -> None:
    sidecar = make_sample_sidecar(0, timestamp_ms=TS)
    payload = patch_payload(
        {"id": "w1"},
        _text_map(),
        150,
        sidecar_template=sidecar,
        annotation_template=_annotation(),
        audio_duration=300,
    )
    assert payload["ok"] is True
    assert payload["applied"] is False
    assert payload["needs_template"] is False
    assert payload["lpr"] == 150
    assert payload["percent"] == 50.0

    decoded = base64.b64decode(payload["sidecar_b64"])
    parsed = read_azw3f_bytes(decoded)
    assert parsed["lpr"] == 150
    assert parsed["fpr"] == 150

    annotation = json.loads(payload["annotation"].split("=", 1)[1])
    assert annotation["position"]["pos"] == 150
    assert annotation["position"]["begin"] == 150


def test_payload_without_a_template_is_honest() -> None:
    payload = patch_payload(
        {"id": "w1"},
        _text_map(),
        150,
        sidecar_template=None,
        annotation_template=None,
        audio_duration=300,
    )
    assert payload["ok"] is True
    assert payload["needs_template"] is True
    assert payload["sidecar_b64"] is None
    assert payload["annotation"] is None
    assert payload["lpr"] == 150
    assert "template" in payload["message"]


def test_payload_for_epub_only_returns_a_manual_location() -> None:
    payload = patch_payload(
        {"id": "w1"},
        _text_map(bytes_space=False),
        150,
        sidecar_template=make_sample_sidecar(0),
        annotation_template=_annotation(),
        audio_duration=300,
    )
    assert payload["ok"] is True
    assert payload["manual_location"] is True
    assert payload["sidecar_b64"] is None
    assert payload["target"]["lpr"] is None
    assert payload["target"]["percent"] == 50.0


@pytest.mark.skipif(
    not Path(
        "/tmp/opencode/kindle-sapiens/device-verify"
    ).is_dir(),
    reason="real Sapiens sidecar not available",
)
def test_real_sapiens_sidecar_reads_expected_position() -> None:
    paths = list(
        Path("/tmp/opencode/kindle-sapiens/device-verify").glob("*.azw3f")
    )
    if not paths:
        pytest.skip("no sidecar")
    parsed = read_azw3f(paths[0])
    assert parsed["lpr"] == 15556
    assert parsed["fpr"] == 15556
    assert [item["position"] for item in parsed["page_history"]] == [
        60400,
        61431,
        15556,
    ]
