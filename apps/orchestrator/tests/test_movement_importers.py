"""Tests for the GPX/TCX importers and immutable raw-file storage.

Every fixture is synthetic around the origin; no coordinate in this file comes
from a real place. The clean GPX/TCX pair carries 120 one-second samples whose
geodesic length is pinned below so both importers and the metrics pipeline can
be checked against the same known distance.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import pytest

from app.modules.movement.importers import detect_format, parse_gpx, parse_tcx, store_raw
from app.modules.movement.settings import MovementSettings

FIXTURES = Path(__file__).parent / "fixtures" / "movement"
CLEAN_GPX = FIXTURES / "clean.gpx"
CLEAN_TCX = FIXTURES / "clean.tcx"
TWO_SEGMENTS_GPX = FIXTURES / "two_segments.gpx"
SPIKE_GPX = FIXTURES / "spike.gpx"

#: Geodesic length of the clean fixture, WGS-84, metres.
CLEAN_DISTANCE_M = 156.90347192691073
#: 2024-01-01T00:00:00Z in UTC epoch milliseconds (the fixture start).
BASE_MS = 1_704_067_200_000
#: One second in milliseconds.
SECOND_MS = 1_000


def test_parse_gpx_reads_time_elevation_hr_and_cadence():
    points = parse_gpx(CLEAN_GPX.read_bytes())

    assert len(points) == 120
    assert [p.t_ms for p in points] == sorted(p.t_ms for p in points)
    assert points[0].t_ms == BASE_MS
    assert points[-1].t_ms == BASE_MS + 119 * SECOND_MS
    assert points[0].lat == pytest.approx(0.0)
    assert points[0].lon == pytest.approx(0.0)
    assert points[0].ele_m == pytest.approx(10.0)
    assert points[0].hr == 120
    assert points[0].cadence_spm == pytest.approx(60.0)
    # The fixture carries a cadence marker on every point.
    assert all(p.cadence_spm == pytest.approx(60.0) for p in points)


def test_parse_gpx_keeps_both_track_segments_in_wall_order():
    points = parse_gpx(TWO_SEGMENTS_GPX.read_bytes())

    assert len(points) == 120
    times = [p.t_ms for p in points]
    assert times == sorted(times)
    # The second <trkseg> starts 61 s after the last point of the first.
    assert points[60].t_ms - points[59].t_ms == 61 * SECOND_MS


def test_parse_tcx_reads_time_position_altitude_hr_and_speed():
    points = parse_tcx(CLEAN_TCX.read_bytes())

    assert len(points) == 120
    assert [p.t_ms for p in points] == sorted(p.t_ms for p in points)
    assert points[0].t_ms == BASE_MS
    assert points[0].lat == pytest.approx(0.0)
    assert points[0].lon == pytest.approx(0.0)
    assert points[0].ele_m == pytest.approx(10.0)
    assert points[0].hr == 120
    assert points[0].speed_mps == pytest.approx(1.318517)
    assert points[-1].lat == pytest.approx(0.0010)
    assert points[-1].lon == pytest.approx(0.0010)


def test_parsers_reject_malformed_input():
    with pytest.raises(ValueError):
        parse_gpx(b"not xml")
    with pytest.raises(ValueError):
        parse_tcx(b"not xml")
    with pytest.raises(ValueError):
        parse_gpx(b'<?xml version="1.0"?><notgpx/>')


def test_parsers_reject_dtd_bearing_documents():
    # Well-formed documents that differ from the clean fixtures only by a
    # harmless DTD: the declaration alone is the reason they are rejected,
    # because GPX/TCX never need one.
    gpx_body = CLEAN_GPX.read_bytes().split(b"?>", 1)[1]
    tcx_body = CLEAN_TCX.read_bytes().split(b"?>", 1)[1]
    doctype_gpx = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<!DOCTYPE gpx [<!ENTITY laughs "ha">]>' + gpx_body
    )
    doctype_tcx = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<!DOCTYPE TrainingCenterDatabase>" + tcx_body
    )

    with pytest.raises(ValueError, match="must not declare a DTD"):
        parse_gpx(doctype_gpx)
    with pytest.raises(ValueError, match="must not declare a DTD"):
        parse_tcx(doctype_tcx)

    # Case-insensitive: lowercase and entity-only variants are equally rejected.
    with pytest.raises(ValueError, match="must not declare a DTD"):
        parse_gpx(doctype_gpx.replace(b"<!DOCTYPE", b"<!doctype"))
    with pytest.raises(ValueError, match="must not declare a DTD"):
        parse_tcx(doctype_tcx.replace(b"<!ENTITY", b"<!entity"))
    with pytest.raises(ValueError, match="must not declare a DTD"):
        parse_gpx(
            CLEAN_GPX.read_bytes().replace(b"<gpx ", b'<!ENTITY laughs "ha"><gpx ', 1)
        )

    # The same bytes without a DTD still parse.
    assert parse_gpx(CLEAN_GPX.read_bytes())
    assert parse_tcx(CLEAN_TCX.read_bytes())


def test_detect_format_maps_extensions_and_content_types():
    assert detect_format("walk.gpx", None) == "gpx"
    assert detect_format("walk.TCX", None) == "tcx"
    assert detect_format("no-extension", "application/gpx+xml") == "gpx"
    assert detect_format("no-extension", "application/vnd.garmin.tcx+xml") == "tcx"
    with pytest.raises(ValueError):
        detect_format("walk.fit", None)
    with pytest.raises(ValueError):
        detect_format("walk.txt", "text/plain")


def test_store_raw_writes_private_content_addressed_file(tmp_path):
    settings = MovementSettings(raw_dir=tmp_path / "movement" / "raw")
    data = CLEAN_GPX.read_bytes()

    digest, path = store_raw(settings, data, "gpx")

    assert digest == hashlib.sha256(data).hexdigest()
    assert path == settings.raw_dir / f"{digest}.gpx"
    assert path.read_bytes() == data
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_store_raw_is_idempotent_for_identical_bytes(tmp_path):
    settings = MovementSettings(raw_dir=tmp_path / "movement" / "raw")
    data = CLEAN_TCX.read_bytes()

    digest_one, path_one = store_raw(settings, data, "tcx")
    first_mtime = path_one.stat().st_mtime_ns
    digest_two, path_two = store_raw(settings, data, "tcx")

    assert (digest_one, path_one) == (digest_two, path_two)
    assert path_one.stat().st_mtime_ns == first_mtime
    assert len(list(settings.raw_dir.iterdir())) == 1
    assert stat.S_IMODE(path_one.stat().st_mode) == 0o600


def test_store_raw_rejects_unknown_format(tmp_path):
    settings = MovementSettings(raw_dir=tmp_path / "raw")
    with pytest.raises(ValueError):
        store_raw(settings, b"data", "fit")
    assert not (tmp_path / "raw").exists() or not any(
        os.scandir(tmp_path / "raw")
    )
