"""Read and patch Kindle native-reader sidecars.

The formats are the binary KRDS stores (``.azw3f``/``.azw3r``) and the small
``<prefix>=<json>`` annotation files under ``system/userannotlogsDir``. This
module deliberately has no device I/O: it returns bytes/text for the USB watcher
or a Kindle-side scriptlet to apply.

The sidecar is patched by splicing complete value frames, so a position that
grows from four digits to five (or six) does not corrupt the store. Every value
outside the patched frames stays byte-identical. Patching is idempotent when the
same timestamp is supplied.
"""

from __future__ import annotations

import base64
import copy
import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SIGNATURE = b"\x00\x00\x00\x00\x00\x1A\xB1\x26"

_DATATYPE_BOOLEAN = 0
_DATATYPE_INT = 1
_DATATYPE_LONG = 2
_DATATYPE_UTF = 3
_DATATYPE_DOUBLE = 4
_DATATYPE_SHORT = 5
_DATATYPE_FLOAT = 6
_DATATYPE_BYTE = 7
_DATATYPE_CHAR = 9
_DATATYPE_OBJECT_BEGIN = 254
_DATATYPE_OBJECT_END = 255

_ONE_BYTE = {
    _DATATYPE_BOOLEAN,
    _DATATYPE_BYTE,
    _DATATYPE_CHAR,
}


def _utc_iso(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000.0, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass
class _Node:
    kind: str
    frame_start: int
    frame_end: int
    value: Any = None
    name: str | None = None
    items: list[_Node] = field(default_factory=list)
    value_start: int | None = None
    value_end: int | None = None


class _Parser:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def parse(self) -> list[_Node]:
        if not self.data.startswith(SIGNATURE):
            raise ValueError("not a Kindle reader data store")
        self.offset = len(SIGNATURE)
        first = self._value()
        if first.kind != "long" or first.value != 1:
            raise ValueError("unsupported reader data store version")
        count_node = self._value()
        if count_node.kind != "int" or count_node.value < 0:
            raise ValueError("invalid reader data store object count")
        return [self._value() for _ in range(int(count_node.value))]

    def _need(self, length: int) -> None:
        if self.offset + length > len(self.data):
            raise ValueError("truncated reader data store")

    def _value(self) -> _Node:
        start = self.offset
        self._need(1)
        datatype = self.data[self.offset]
        self.offset += 1
        if datatype in _ONE_BYTE:
            self._need(1)
            value = self.data[self.offset]
            self.offset += 1
            return _Node(
                kind="bool" if datatype == 0 else "byte",
                frame_start=start,
                frame_end=self.offset,
                value=bool(value) if datatype == 0 else value,
            )
        if datatype == _DATATYPE_INT:
            self._need(4)
            value = int.from_bytes(self.data[self.offset : self.offset + 4], "big", signed=True)
            self.offset += 4
            return _Node("int", start, self.offset, value=value)
        if datatype == _DATATYPE_LONG:
            self._need(8)
            value = int.from_bytes(self.data[self.offset : self.offset + 8], "big", signed=True)
            self.offset += 8
            return _Node("long", start, self.offset, value=value)
        if datatype == _DATATYPE_UTF:
            self._need(1)
            empty = self.data[self.offset]
            self.offset += 1
            if empty:
                return _Node("utf", start, self.offset, value="", value_start=self.offset, value_end=self.offset)
            self._need(2)
            length = int.from_bytes(self.data[self.offset : self.offset + 2], "big")
            self.offset += 2
            self._need(length)
            value_start = self.offset
            value = self.data[self.offset : self.offset + length].decode("utf-8", errors="replace")
            self.offset += length
            return _Node(
                "utf",
                start,
                self.offset,
                value=value,
                value_start=value_start,
                value_end=self.offset,
            )
        if datatype == _DATATYPE_DOUBLE:
            self._need(8)
            value = int.from_bytes(self.data[self.offset : self.offset + 8], "big")
            self.offset += 8
            return _Node("double", start, self.offset, value=value)
        if datatype == _DATATYPE_SHORT:
            self._need(2)
            value = int.from_bytes(self.data[self.offset : self.offset + 2], "big", signed=True)
            self.offset += 2
            return _Node("short", start, self.offset, value=value)
        if datatype == _DATATYPE_FLOAT:
            self._need(4)
            value = int.from_bytes(self.data[self.offset : self.offset + 4], "big")
            self.offset += 4
            return _Node("float", start, self.offset, value=value)
        if datatype == _DATATYPE_OBJECT_BEGIN:
            name = self._utf_payload()
            items: list[_Node] = []
            while True:
                self._need(1)
                if self.data[self.offset] == _DATATYPE_OBJECT_END:
                    self.offset += 1
                    break
                items.append(self._value())
            return _Node(
                "object",
                start,
                self.offset,
                name=name,
                items=items,
            )
        if datatype == _DATATYPE_OBJECT_END:
            raise ValueError("unexpected reader data store object end")
        raise ValueError(f"unknown reader data store datatype {datatype}")

    def _utf_payload(self) -> str:
        """Read a UTF payload without the leading datatype byte.

        KRDS writes an object's name as ``decode_next(DATATYPE_UTF)``: the
        caller already consumed the object-begin byte, so the stream starts at
        the empty-string boolean, not another datatype marker.
        """
        self._need(1)
        empty = self.data[self.offset]
        self.offset += 1
        if empty:
            return ""
        self._need(2)
        length = int.from_bytes(self.data[self.offset : self.offset + 2], "big")
        self.offset += 2
        self._need(length)
        value = self.data[self.offset : self.offset + length].decode(
            "utf-8", errors="replace"
        )
        self.offset += length
        return value


def _objects(nodes: Iterable[_Node], name: str) -> list[_Node]:
    return [
        node
        for node in nodes
        if node.kind == "object" and node.name == name
    ]


def _object(nodes: Iterable[_Node], name: str) -> _Node | None:
    found = _objects(nodes, name)
    return found[0] if found else None


def _int_value(node: _Node | None, default: int = 0) -> int:
    if node is None or node.kind not in {"int", "long", "short", "byte"}:
        return default
    return int(node.value)


def _utf_value(node: _Node | None) -> str:
    if node is None or node.kind != "utf":
        return ""
    return str(node.value)


def _position_value(node: _Node | None) -> int | None:
    text = _utf_value(node)
    if not text.strip():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_bytes(data: bytes) -> tuple[list[_Node], dict[str, Any]]:
    root = _Parser(data).parse()
    fpr_node = _object(root, "fpr")
    lpr_node = _object(root, "lpr")
    history_node = _object(root, "page.history.store")

    lpr = None
    lpr_time = None
    if lpr_node is not None and len(lpr_node.items) >= 3:
        lpr = _position_value(lpr_node.items[1])
        lpr_time = _int_value(lpr_node.items[2], -1)
    fpr = None
    fpr_time = None
    if fpr_node is not None and len(fpr_node.items) >= 2:
        fpr = _position_value(fpr_node.items[0])
        fpr_time = _int_value(fpr_node.items[1], -1)

    history: list[dict[str, Any]] = []
    if history_node is not None and history_node.items:
        count = _int_value(history_node.items[0], 0)
        for item in history_node.items[1 : 1 + max(0, count)]:
            if item.kind != "object" or item.name != "page.history.record":
                continue
            if len(item.items) < 2:
                continue
            position = _position_value(item.items[0])
            timestamp = _int_value(item.items[1], -1)
            if position is None:
                continue
            history.append(
                {
                    "position": position,
                    "time_ms": timestamp,
                    "time": _utc_iso(timestamp) if timestamp > 0 else None,
                }
            )

    return root, {
        "lpr": lpr,
        "fpr": fpr,
        "lpr_time_ms": lpr_time,
        "lpr_time": _utc_iso(lpr_time) if lpr_time and lpr_time > 0 else None,
        "fpr_time_ms": fpr_time,
        "fpr_time": _utc_iso(fpr_time) if fpr_time and fpr_time > 0 else None,
        "page_history": history,
        "size": len(data),
    }


def read_azw3f_bytes(data: bytes) -> dict[str, Any]:
    """Decode ``lpr``/``fpr``/page history from sidecar bytes."""
    _, payload = _parse_bytes(data)
    if payload["lpr"] is None:
        raise ValueError("sidecar has no lpr position")
    return payload


def read_azw3f(path: str | Path) -> dict[str, Any]:
    return read_azw3f_bytes(Path(path).read_bytes())


def _utf_frame(value: str) -> bytes:
    encoded = value.encode("utf-8")
    if len(encoded) > 0xFFFF:
        raise ValueError("sidecar position string is too long")
    return b"\x03\x00" + len(encoded).to_bytes(2, "big") + encoded


def _utf_payload(value: str) -> bytes:
    """UTF bytes without the datatype marker (object names)."""
    encoded = value.encode("utf-8")
    if len(encoded) > 0xFFFF:
        raise ValueError("sidecar object name is too long")
    return b"\x00" + len(encoded).to_bytes(2, "big") + encoded


def _long_frame(value: int) -> bytes:
    return b"\x02" + int(value).to_bytes(8, "big", signed=True)


def _int_frame(value: int) -> bytes:
    return b"\x01" + int(value).to_bytes(4, "big", signed=True)


def _object_frame(name: str, payload: bytes) -> bytes:
    return b"\xfe" + _utf_payload(name) + payload + b"\xff"


def _apply_replacements(
    data: bytes, replacements: list[tuple[int, int, bytes]]
) -> bytes:
    ordered = sorted(replacements, key=lambda item: item[0], reverse=True)
    result = bytearray(data)
    previous_start = len(data) + 1
    for start, end, payload in ordered:
        if end > previous_start:
            raise ValueError("overlapping sidecar patches")
        result[start:end] = payload
        previous_start = start
    return bytes(result)


def patch_azw3f(
    src_bytes: bytes, position: int, timestamp_ms: int | None = None
) -> bytes:
    """Return a patched sidecar with a variable-length-safe position splice."""
    target = int(position)
    if target < 0:
        raise ValueError("position must be non-negative")
    stamp = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    root, _ = _parse_bytes(src_bytes)
    replacements: list[tuple[int, int, bytes]] = []

    lpr = _object(root, "lpr")
    if lpr is None or len(lpr.items) < 3:
        raise ValueError("sidecar has no patchable lpr")
    lpr_position = lpr.items[1]
    lpr_time = lpr.items[2]
    if lpr_position.kind != "utf" or lpr_time.kind != "long":
        raise ValueError("sidecar lpr has an unexpected shape")
    replacements.append(
        (lpr_position.frame_start, lpr_position.frame_end, _utf_frame(str(target)))
    )
    replacements.append((lpr_time.frame_start, lpr_time.frame_end, _long_frame(stamp)))

    fpr = _object(root, "fpr")
    if fpr is not None and fpr.items and fpr.items[0].kind == "utf":
        replacements.append(
            (fpr.items[0].frame_start, fpr.items[0].frame_end, _utf_frame(str(target)))
        )

    history = _object(root, "page.history.store")
    if history is not None:
        count_node = history.items[0] if history.items else None
        records = [
            item
            for item in (history.items[1:] if history.items else [])
            if item.kind == "object" and item.name == "page.history.record"
        ]
        if records:
            latest = max(
                records,
                key=lambda item: _int_value(item.items[1], -1)
                if len(item.items) >= 2
                else -1,
            )
            if len(latest.items) >= 2 and latest.items[0].kind == "utf":
                replacements.append(
                    (
                        latest.items[0].frame_start,
                        latest.items[0].frame_end,
                        _utf_frame(str(target)),
                    )
                )
                if latest.items[1].kind == "long":
                    replacements.append(
                        (
                            latest.items[1].frame_start,
                            latest.items[1].frame_end,
                            _long_frame(stamp),
                        )
                    )
        else:
            record = _object_frame(
                "page.history.record",
                _utf_frame(str(target)) + _long_frame(stamp),
            )
            # Insert just before the store's OBJECT_END marker and bump count.
            replacements.append((history.frame_end - 1, history.frame_end - 1, record))
            if count_node is not None and count_node.kind == "int":
                replacements.append(
                    (
                        count_node.frame_start,
                        count_node.frame_end,
                        _int_frame(_int_value(count_node, 0) + 1),
                    )
                )

    patched = _apply_replacements(src_bytes, replacements)
    _, check = _parse_bytes(patched)
    if check["lpr"] != target:
        raise ValueError("sidecar patch did not re-parse to the target position")
    return patched


def _annotation_records(
    text: str,
) -> list[tuple[str | None, dict[str, Any]]]:
    """Parse one or more JSONP records from a Kindle annotation file.

    The native reader appends a record every time the book is opened, so a
    real ``annotation_*`` file can contain several ``<prefix>=<json>`` lines.
    Older/synthetic files may contain a single bare JSON object. Invalid lines
    are skipped; callers decide whether an empty result is an error.
    """
    stripped = text.lstrip("\ufeff").strip()
    if not stripped:
        return []
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return [(None, parsed)]
    records: list[tuple[str | None, dict[str, Any]]] = []
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        prefix, separator, body = line.partition("=")
        if not separator:
            prefix = None
            body = line
        try:
            parsed = json.loads(body.strip())
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            records.append((prefix, parsed))
    if records:
        return records
    # A pretty-printed JSON body after ``prefix=`` spans lines; parse it whole.
    prefix, separator, body = stripped.partition("=")
    if separator:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return []
        if isinstance(parsed, dict):
            return [(prefix, parsed)]
    return []


def _newest_annotation(
    records: list[tuple[str | None, dict[str, Any]]],
) -> tuple[str | None, dict[str, Any]] | None:
    """Return the newest record, falling back to the last line on ties."""
    if not records:
        return None
    newest = records[-1]
    newest_stamp = str(newest[1].get("modificationDate") or "")
    for record in records:
        stamp = str(record[1].get("modificationDate") or "")
        if stamp > newest_stamp:
            newest = record
            newest_stamp = stamp
    return newest


def read_annotation_bytes(data: bytes) -> dict[str, Any]:
    text = data.decode("utf-8-sig")
    newest = _newest_annotation(_annotation_records(text))
    if newest is None:
        raise ValueError("annotation is not valid JSONP")
    return newest[1]


def read_annotation(path: str | Path) -> dict[str, Any]:
    return read_annotation_bytes(Path(path).read_bytes())


def parse_annotation(value: str | dict[str, Any] | None) -> dict[str, Any] | None:
    """Accept an annotation dict, JSON object text, or ``<prefix>=<json>``."""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    text = value.strip()
    if not text:
        return None
    newest = _newest_annotation(_annotation_records(text))
    if newest is None:
        raise ValueError("annotation is not valid JSONP")
    return newest[1]


def patch_annotation(
    src_text_or_dict: str | dict[str, Any],
    position: int,
    timestamp: str | None = None,
) -> str:
    """Patch a last-position annotation and return ``<prefix>=<json>`` text."""
    prefix: str | None = None
    if isinstance(src_text_or_dict, dict):
        payload = copy.deepcopy(src_text_or_dict)
    else:
        newest = _newest_annotation(_annotation_records(src_text_or_dict))
        if newest is None:
            raise ValueError("annotation is not valid JSONP")
        prefix, newest_payload = newest
        payload = copy.deepcopy(newest_payload)
    if not isinstance(payload, dict):
        raise ValueError("annotation payload is not an object")  # noqa: TRY004
    stamp = timestamp or _utc_iso(int(time.time() * 1000))
    current = payload.get("position")
    if not isinstance(current, dict):
        current = {}
        payload["position"] = current
    current["pos"] = int(position)
    current["begin"] = int(position)
    payload["modificationDate"] = stamp
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"{prefix}={encoded}\n" if prefix else encoded


def make_sample_sidecar(
    position: int,
    *,
    timestamp_ms: int | None = None,
    page_history: list[tuple[int, int]] | None = None,
) -> bytes:
    """Build a small, KRDS-parseable sidecar for tests and the demo.

    This is not a device template: for a real book pass the matching
    ``.azw3f`` as ``sidecar_template`` so the unknown fields are preserved.
    """
    stamp = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)
    history = page_history or [
        (max(0, int(position) - 500), max(0, stamp - 60_000)),
        (int(position), stamp),
    ]
    records = b"".join(
        _object_frame(
            "page.history.record", _utf_frame(str(pos)) + _long_frame(ts)
        )
        for pos, ts in history
    )
    body = (
        _long_frame(1)
        + _int_frame(3)
        + _object_frame(
            "fpr",
            _utf_frame(str(position))
            + _long_frame(stamp)
            + _long_frame(-1)
            + _utf_frame("")
            + _utf_frame(""),
        )
        + _object_frame(
            "page.history.store", _int_frame(len(history)) + records
        )
        + _object_frame(
            "lpr",
            _int_frame(2) + _utf_frame(str(position)) + _long_frame(stamp),
        )
    )
    return SIGNATURE + body


def patch_payload(
    work: Any,
    text_map: Any,
    audio_seconds: float,
    *,
    sidecar_template: bytes | None,
    annotation_template: str | None,
    audio_duration: float | None = None,
    manual_anchors: list[dict[str, Any]] | None = None,
    audio_end_seconds: float | None = None,
    recall_max_seconds: float = 120.0,
    recall_default_seconds: float = 45.0,
) -> dict[str, Any]:
    """Return a patched sidecar payload; never claims it was written."""
    from app.modules.library.reading.mapping import TextAudioMap

    duration = float(audio_duration or 0.0)
    if duration <= 0 and isinstance(work, dict):
        duration = float(work.get("total_seconds") or 0.0)
    elif duration <= 0:
        duration = float(getattr(work, "total_seconds", 0.0) or 0.0)
    if duration <= 0:
        return {
            "ok": False,
            "error": "no_audio",
            "message": "The work has no known audio duration.",
            "needs_template": sidecar_template is None,
        }

    mapping = TextAudioMap(
        text_map,
        duration,
        manual_anchors=manual_anchors,
        audio_end_seconds=audio_end_seconds,
        recall_max_seconds=recall_max_seconds,
        recall_default_seconds=recall_default_seconds,
    )
    target = mapping.audio_to_lpr(audio_seconds)
    if target.get("lpr") is None:
        return {
            "ok": True,
            "applied": False,
            "manual_location": True,
            "needs_template": False,
            "target": target,
            "audio_seconds": round(float(audio_seconds), 3),
            "sidecar_b64": None,
            "annotation": None,
            "message": (
                "This text source is EPUB-only; use the percent/manual location "
                "card because no Kindle sidecar byte space is available."
            ),
        }

    target_lpr = int(target["lpr"])
    sidecar_b64 = None
    if sidecar_template is not None:
        sidecar_b64 = base64.b64encode(
            patch_azw3f(sidecar_template, target_lpr)
        ).decode("ascii")
    annotation = None
    if annotation_template is not None:
        annotation = patch_annotation(annotation_template, target_lpr)

    needs_template = sidecar_b64 is None
    return {
        "ok": True,
        "applied": False,
        "manual_location": False,
        "needs_template": needs_template,
        "needs_annotation_template": annotation is None,
        "lpr": target_lpr,
        "percent": target["percent"],
        "audio_seconds": round(float(audio_seconds), 3),
        "chapter_no": target["chapter_no"],
        "book_chapter_no": target["book_chapter_no"],
        "chapter_title": target["chapter_title"],
        "chapter_fraction": target["chapter_fraction"],
        "paragraph_text": target["paragraph_text"],
        "target": target,
        "sidecar_b64": sidecar_b64,
        "annotation": annotation,
        "message": (
            "Payload ready; apply it over USB (the API does not write to the Kindle)."
            if not needs_template
            else "Target position ready, but no sidecar template is configured."
        ),
    }
