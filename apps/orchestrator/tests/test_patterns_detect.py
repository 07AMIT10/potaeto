"""Episode detection reads rollups and must never invent data for a gap."""

from app.patterns.detect import (
    EpisodeDraft,
    SignalSpec,
    detect_episodes,
    detect_host_episodes,
)
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.host_schema import ensure_host_schema
from app.telemetry.schema import ensure_telemetry_schema

MINUTE_MS = 60_000
BASE_MS = 1_800_000_000_000


def _insert_1m(conn, bucket_ms, light, sound, n=60):
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, light_avg, light_max, sound_avg, sound_max, n_light, n_sound) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (bucket_ms, n, light, light, sound, sound, n, n),
    )


def test_detects_a_light_step(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0 if minute < 60 else 80, 12)
    conn.commit()
    episodes = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + 120 * MINUTE_MS,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    assert len(episodes) == 1
    assert episodes[0].start_ms == BASE_MS + 60 * MINUTE_MS
    assert episodes[0].quality > 0.8
    conn.close()


def test_gap_produces_low_quality_and_no_notification(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(30):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0, 12)
    for minute in range(50, 80):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 80, 12)
    conn.commit()
    episodes = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + 80 * MINUTE_MS,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    assert episodes == [] or all(e.quality < 0.8 for e in episodes)
    conn.close()


def test_noise_does_not_create_an_episode(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0 if minute % 2 else 5, 12)
    conn.commit()
    assert (
        detect_episodes(
            conn,
            since_ms=BASE_MS,
            until_ms=BASE_MS + 120 * MINUTE_MS,
            specs=[SignalSpec("light", "up", 20, 180)],
        )
        == []
    )
    conn.close()


def test_episode_carries_signals_evidence_and_dedupe_key(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0 if minute < 60 else 80, 12)
    conn.commit()
    episode = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + 120 * MINUTE_MS,
        specs=[SignalSpec("light", "up", 20, 180)],
    )[0]
    assert episode.kind == "light_step"
    assert episode.signals["light"]["before"] == 0
    assert episode.signals["light"]["during"] == 80
    assert episode.signals["light"]["delta"] == 80
    assert episode.evidence["coverage"] == 1.0
    assert episode.evidence["gap_count"] == 0
    assert episode.dedupe_key == (
        f"room:light_step:{episode.start_ms}:{episode.end_ms}"
    )
    assert isinstance(episode, EpisodeDraft)
    conn.close()


def test_signals_within_fifteen_minutes_merge(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        light = 80 if (60 <= minute < 70 or minute >= 80) else 0
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, light, 12)
    conn.commit()
    episodes = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + 120 * MINUTE_MS,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    # The light is back on for minutes 60-69 and 80-120; the 10-minute gap
    # between the two runs is inside the 15-minute merge window.
    assert len(episodes) == 1
    assert episodes[0].start_ms == BASE_MS + 60 * MINUTE_MS
    assert set(episodes[0].signals) == {"light"}
    conn.close()


def test_signals_farther_than_fifteen_minutes_stay_separate(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(140):
        light = 80 if (60 <= minute < 70 or 90 <= minute < 100) else 0
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, light, 12)
    conn.commit()
    episodes = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + 140 * MINUTE_MS,
        specs=[SignalSpec("light", "up", 20, 180)],
    )
    assert [e.start_ms for e in episodes] == [
        BASE_MS + 60 * MINUTE_MS,
        BASE_MS + 90 * MINUTE_MS,
    ]
    conn.close()


def test_host_wifi_drop_is_detected(tmp_path):
    conn = connect_telemetry_db(tmp_path / "host.db")
    ensure_host_schema(conn)
    for minute in range(120):
        rssi = -40 if minute < 60 else -70
        conn.execute(
            "INSERT INTO host_samples (ts_ms, wifi_rssi_dbm) VALUES (?, ?)",
            (BASE_MS + minute * MINUTE_MS, rssi),
        )
    conn.commit()
    episodes = detect_host_episodes(
        conn, since_ms=BASE_MS, until_ms=BASE_MS + 120 * MINUTE_MS
    )
    assert len(episodes) == 1
    assert episodes[0].scope == "system"
    assert episodes[0].kind == "wifi_drop"
    assert episodes[0].signals["wifi"]["delta"] == -30
    conn.close()
