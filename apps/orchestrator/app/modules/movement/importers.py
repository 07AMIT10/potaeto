"""Importers for GPX and TCX tracks, plus immutable raw-file storage.

Both parsers return :class:`app.modules.movement.types.Point` values in wall-clock
order. TCX is parsed with the standard library; GPX goes through ``gpxpy``.
Nothing here touches the database: the API layer stores the bytes with
:func:`store_raw` and then feeds the parsed points to the metrics pipeline.

FIT import is deliberately absent in v1 (it arrives with watch support).
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import gpxpy

from app.modules.movement.settings import MovementSettings
from app.modules.movement.types import Point

_SUPPORTED_FORMATS = ("gpx", "tcx")
_EXTENSION_FORMATS = {
    ".gpx": "gpx",
    ".tcx": "tcx",
}
_CONTENT_TYPE_FORMATS = {
    "application/gpx+xml": "gpx",
    "application/xml+gpx": "gpx",
    "application/vnd.garmin.tcx+xml": "tcx",
    "application/tcx+xml": "tcx",
}

#: A DTD is the only door to entity-expansion abuse (billion laughs). GPX/TCX
#: never declare one, so any document carrying these markers is rejected
#: unread. Matching is case-insensitive because XML's own case rules do not
#: survive the wild.
_DTD_MARKERS = (b"<!DOCTYPE", b"<!ENTITY")


def _reject_dtd(data: bytes) -> None:
    """Reject XML that declares a DTD or internal entities.

    Raises:
        ValueError: so the API layer answers the import with a 400.
    """
    upper = data.upper()
    if any(marker in upper for marker in _DTD_MARKERS):
        raise ValueError("movement import must not declare a DTD")


def _local_name(tag: str) -> str:
    """Return an XML tag without its ``{namespace}`` prefix."""
    return tag.rsplit("}", 1)[-1]


def _epoch_ms(value: datetime | None) -> int | None:
    """Convert a parsed datetime to UTC epoch milliseconds."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return round(value.timestamp() * 1000)


def _extension_values(point: gpxpy.gpx.GPXTrackPoint) -> dict[str, float]:
    """Collect HR/cadence/speed values from a GPX point's extensions.

    Tags are matched by local name so Garmin, Strava, and plain ``hr``/``cad``
    extensions all read the same way.
    """
    values: dict[str, float] = {}
    for extension in point.extensions:
        for node in extension.iter():
            name = _local_name(node.tag).lower()
            if not node.text:
                continue
            text = node.text.strip()
            if not text:
                continue
            if name in {"hr", "heartrate", "heartratebpm"}:
                try:
                    values.setdefault("hr", float(text))
                except ValueError:
                    continue
            elif name in {"cad", "cadence"}:
                try:
                    values.setdefault("cadence_spm", float(text))
                except ValueError:
                    continue
            elif name == "speed":
                try:
                    values.setdefault("speed_mps", float(text))
                except ValueError:
                    continue
    return values


def parse_gpx(data: bytes) -> list[Point]:
    """Parse GPX bytes into points ordered as they appear in the document.

    Reads time, elevation, heart rate, cadence, and speed (when present).
    Points without a timestamp are skipped because the pipeline cannot place
    them on a timeline.

    Raises:
        ValueError: if the bytes are not a GPX document or contain no points.
    """
    _reject_dtd(data)
    try:
        document = gpxpy.parse(data.decode("utf-8"))
    except (UnicodeDecodeError, ET.ParseError, ValueError) as exc:
        raise ValueError("invalid GPX document") from exc
    except Exception as exc:  # gpxpy raises its own parser errors
        raise ValueError("invalid GPX document") from exc

    points: list[Point] = []
    for track in document.tracks:
        for segment in track.segments:
            for track_point in segment.points:
                t_ms = _epoch_ms(track_point.time)
                if t_ms is None:
                    continue
                values = _extension_values(track_point)
                hr = values.get("hr")
                points.append(
                    Point(
                        t_ms=t_ms,
                        lat=float(track_point.latitude),
                        lon=float(track_point.longitude),
                        ele_m=track_point.elevation,
                        hr=round(hr) if hr is not None else None,
                        cadence_spm=values.get("cadence_spm"),
                        speed_mps=values.get("speed_mps"),
                    )
                )
    if not points:
        raise ValueError("GPX document contains no timed track points")
    return points


def _descendant_text(element: ET.Element, name: str) -> str | None:
    """Return the stripped text of the first descendant with a local name."""
    for child in element.iter():
        if _local_name(child.tag) == name and child.text and child.text.strip():
            return child.text.strip()
    return None


def _float_text(element: ET.Element, name: str) -> float | None:
    """Read a float descendant, returning ``None`` when absent or malformed."""
    text = _descendant_text(element, name)
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _int_text(element: ET.Element, name: str) -> int | None:
    """Read an integer descendant, returning ``None`` when absent or invalid."""
    value = _float_text(element, name)
    return round(value) if value is not None else None


def parse_tcx(data: bytes) -> list[Point]:
    """Parse TCX bytes into points ordered as they appear in the document.

    Reads time, position, altitude, heart rate, and speed (both the direct
    ``Speed`` element and the ``TPX`` extension form).

    Raises:
        ValueError: if the bytes are not a TCX document or contain no points.
    """
    _reject_dtd(data)
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError) as exc:
        raise ValueError("invalid TCX document") from exc

    if _local_name(root.tag) != "TrainingCenterDatabase":
        raise ValueError("invalid TCX document")

    points: list[Point] = []
    for element in root.iter():
        if _local_name(element.tag) != "Trackpoint":
            continue
        t_ms = _epoch_ms(_parse_tcx_time(_descendant_text(element, "Time")))
        if t_ms is None:
            continue
        lat = _float_text(element, "LatitudeDegrees")
        lon = _float_text(element, "LongitudeDegrees")
        if lat is None or lon is None:
            continue
        speed = _float_text(element, "Speed")
        heart_rate = None
        for child in element.iter():
            if _local_name(child.tag) == "HeartRateBpm":
                heart_rate = _int_text(child, "Value")
                break
        points.append(
            Point(
                t_ms=t_ms,
                lat=lat,
                lon=lon,
                ele_m=_float_text(element, "AltitudeMeters"),
                hr=heart_rate,
                speed_mps=speed,
            )
        )
    if not points:
        raise ValueError("TCX document contains no timed track points")
    return points


def _parse_tcx_time(text: str | None) -> datetime | None:
    """Parse a TCX ISO-8601 timestamp (UTC by convention)."""
    if text is None:
        return None
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def detect_format(filename: str, content_type: str | None) -> str:
    """Resolve a supported import format from the filename or content type.

    Returns:
        ``"gpx"`` or ``"tcx"``.

    Raises:
        ValueError: if neither the extension nor the content type is supported.
    """
    extension = Path(filename or "").suffix.lower()
    if extension in _EXTENSION_FORMATS:
        return _EXTENSION_FORMATS[extension]
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type in _CONTENT_TYPE_FORMATS:
        return _CONTENT_TYPE_FORMATS[media_type]
    raise ValueError(f"unsupported movement file format: {filename or 'unknown'}")


def _normalise_format(fmt: str) -> str:
    """Normalise a format name and reject anything outside GPX/TCX."""
    clean = (fmt or "").lower().lstrip(".")
    if clean not in _SUPPORTED_FORMATS:
        raise ValueError(f"unsupported movement file format: {fmt or 'unknown'}")
    return clean


def store_raw(
    settings: MovementSettings,
    data: bytes,
    fmt: str,
) -> tuple[str, Path]:
    """Atomically store raw import bytes and return ``(sha256, path)``.

    The file is content-addressed as ``<raw_dir>/<sha256>.<ext>`` and written
    with mode ``0600`` through a temporary file in the same directory, so a
    crash cannot leave a partial import behind. Identical bytes are a no-op.

    Raises:
        ValueError: if ``fmt`` is not ``gpx`` or ``tcx``.
    """
    clean_format = _normalise_format(fmt)
    digest = hashlib.sha256(data).hexdigest()
    directory = Path(getattr(settings, "raw_dir", settings))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = directory / f"{digest}.{clean_format}"

    if destination.exists():
        os.chmod(destination, 0o600)
        return digest, destination

    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".import-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return digest, destination


__all__ = [
    "detect_format",
    "parse_gpx",
    "parse_tcx",
    "store_raw",
]
