"""Episode detection reads rollups and must never invent data for a gap."""

from app.modules.patterns.cluster import cluster_episodes
from app.modules.patterns.detect import (
    EpisodeDraft,
    SignalSpec,
    detect_episodes,
    detect_host_episodes,
)
from app.modules.telemetry.connection import connect_telemetry_db
from app.modules.telemetry.host_schema import ensure_host_schema
from app.modules.telemetry.schema import ensure_telemetry_schema

MINUTE_MS = 60_000
DAY_MS = 24 * 60 * MINUTE_MS
BASE_MS = 1_800_000_000_000
#: 2027-01-15T00:00:00Z: a midnight-aligned base so ``minute`` is also the
#: UTC local minute-of-day for cluster assertions.
MIDNIGHT_MS = 1_799_971_200_000
LIGHT_UP = [SignalSpec("light", "up", 20, 180)]
SOUND_UP = [SignalSpec("sound", "up", 4, 300)]


def _insert_room(
    conn,
    bucket_ms,
    *,
    light=None,
    sound=None,
    press=None,
    temp=None,
    hum=None,
    n=60,
):
    """Insert one 1m bucket; a ``None`` metric is absent, not zero."""
    conn.execute(
        "INSERT INTO telemetry_1m (bucket_ms, n, light_avg, light_max, n_light,"
        " sound_avg, sound_max, n_sound, press_avg, press_min, press_max, n_press,"
        " temp_avg, temp_min, temp_max, n_temp,"
        " hum_avg, hum_min, hum_max, n_hum)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            bucket_ms,
            n,
            light,
            light,
            n if light is not None else 0,
            sound,
            sound,
            n if sound is not None else 0,
            press,
            press,
            press,
            n if press is not None else 0,
            temp,
            temp,
            temp,
            n if temp is not None else 0,
            hum,
            hum,
            hum,
            n if hum is not None else 0,
        ),
    )


def _insert_1m(conn, bucket_ms, light, sound, n=60):
    _insert_room(conn, bucket_ms, light=light, sound=sound, n=n)


def _fill(conn, minutes, *, light=None, sound=None, press=None, n=60):
    for minute in minutes:
        _insert_room(
            conn,
            BASE_MS + minute * MINUTE_MS,
            light=light(minute) if callable(light) else light,
            sound=sound(minute) if callable(sound) else sound,
            press=press(minute) if callable(press) else press,
            n=n,
        )
    conn.commit()


def _detect(conn, *, since_min=0, until_min, specs=LIGHT_UP):
    return detect_episodes(
        conn,
        since_ms=BASE_MS + since_min * MINUTE_MS,
        until_ms=BASE_MS + until_min * MINUTE_MS,
        specs=specs,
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
    assert len(episodes) == 1
    assert episodes[0].evidence["gap_count"] > 0
    assert episodes[0].quality < 0.8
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
    signal = episode.signals["light"]
    assert signal["before"] == 0
    assert signal["during"] == 80
    assert signal["delta"] == 80
    assert isinstance(signal["start_ms"], int)
    assert isinstance(signal["end_ms"], int)
    assert signal["coverage"] == 1.0
    assert signal["density"] == 1.0
    assert signal["gap_count"] == 0
    assert episode.evidence["coverage"] == 1.0
    assert episode.evidence["gap_count"] == 0
    assert episode.evidence["signals"]["light"]["stuck"] is True
    # The key deliberately omits ``end_ms``: an open run grows every scan and
    # must update this row rather than insert a new one.
    assert episode.dedupe_key == f"room:light_step:{episode.start_ms}"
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


def test_trailing_gap_after_the_run_is_counted(tmp_path):
    """A sensor that stops when the run ends must not score a clean 1.0."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(101):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0 if minute < 60 else 80, 12)
    conn.commit()
    episodes = _detect(conn, until_min=200)
    assert len(episodes) == 1
    assert episodes[0].end_ms == BASE_MS + 101 * MINUTE_MS
    assert episodes[0].evidence["gap_count"] > 0
    assert episodes[0].evidence["adjacent_gap"] is True
    assert episodes[0].quality < 0.8
    conn.close()


def test_run_continues_across_a_ten_minute_gap(tmp_path):
    """High before and after a short gap is one episode, not two."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(101):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 0 if minute < 60 else 80, 12)
    for minute in range(111, 130):
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, 80, 12)
    conn.commit()
    episodes = _detect(conn, until_min=130)
    assert len(episodes) == 1
    assert episodes[0].start_ms == BASE_MS + 60 * MINUTE_MS
    assert episodes[0].end_ms == BASE_MS + 130 * MINUTE_MS
    assert episodes[0].evidence["gap_count"] == 10
    assert episodes[0].quality < 0.8
    conn.close()


def test_stuck_plateau_gets_a_quality_discount(tmp_path):
    """A perfectly flat run is indistinguishable from a pinned sensor."""
    flat = connect_telemetry_db(tmp_path / "flat.db")
    ensure_telemetry_schema(flat)
    varied = connect_telemetry_db(tmp_path / "varied.db")
    ensure_telemetry_schema(varied)
    _fill(flat, range(120), light=lambda m: 0 if m < 60 else 80)
    _fill(
        varied,
        range(120),
        light=lambda m: 0 if m < 60 else (80 if m % 2 else 85),
    )
    flat_episode = _detect(flat, until_min=120)[0]
    varied_episode = _detect(varied, until_min=120)[0]
    assert flat_episode.evidence["stuck"] is True
    assert varied_episode.evidence["stuck"] is False
    assert flat_episode.quality < varied_episode.quality
    assert flat_episode.quality < 1.0
    flat.close()
    varied.close()


def test_secondary_signal_outage_lowers_merged_quality(tmp_path):
    """One signal's outage must discount the whole multi-signal episode."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        light = 0 if minute < 60 else 80
        sound = 12 if minute < 70 else 40
        if 80 <= minute < 90:
            sound = None
        _insert_room(
            conn,
            BASE_MS + minute * MINUTE_MS,
            light=light,
            sound=sound,
        )
    conn.commit()
    episodes = _detect(conn, until_min=120, specs=LIGHT_UP + SOUND_UP)
    assert len(episodes) == 1
    assert set(episodes[0].signals) == {"light", "sound"}
    assert episodes[0].signals["sound"]["gap_count"] == 10
    assert episodes[0].evidence["gap_count"] == 10
    assert episodes[0].quality < 0.8
    conn.close()


def test_light_and_sound_merge_into_one_episode(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(120):
        _insert_room(
            conn,
            BASE_MS + minute * MINUTE_MS,
            light=0 if minute < 60 else 80,
            sound=12 if minute < 70 else 40,
        )
    conn.commit()
    episodes = _detect(conn, until_min=120, specs=LIGHT_UP + SOUND_UP)
    assert len(episodes) == 1
    assert set(episodes[0].signals) == {"light", "sound"}
    assert episodes[0].signals["sound"]["before"] == 12
    # Light starts first and has the larger effect size, so it owns the kind.
    assert episodes[0].kind == "light_step"
    conn.close()


def test_baseline_lead_in_finds_an_onset_just_after_since(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _fill(conn, range(120), light=lambda m: 0 if m < 62 else 80)
    # ``since`` is minute 60; the onset is two minutes later and still needs
    # the 30-minute baseline that sits before the requested window.
    episodes = _detect(conn, since_min=60, until_min=120)
    assert len(episodes) == 1
    assert episodes[0].start_ms == BASE_MS + 62 * MINUTE_MS
    conn.close()


def test_episode_in_progress_at_since_is_not_lost(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _fill(conn, range(120), light=lambda m: 0 if m < 50 else 80)
    episodes = _detect(conn, since_min=60, until_min=120)
    assert len(episodes) == 1
    assert episodes[0].start_ms == BASE_MS + 50 * MINUTE_MS
    conn.close()


def test_a_sparse_minute_is_discounted(tmp_path):
    clean = connect_telemetry_db(tmp_path / "clean.db")
    ensure_telemetry_schema(clean)
    sparse = connect_telemetry_db(tmp_path / "sparse.db")
    ensure_telemetry_schema(sparse)
    _fill(clean, range(120), light=lambda m: 0 if m < 60 else 80)
    for minute in range(120):
        _insert_room(
            sparse,
            BASE_MS + minute * MINUTE_MS,
            light=0 if minute < 60 else 80,
            n=1 if minute == 70 else 60,
        )
    sparse.commit()
    clean_episode = _detect(clean, until_min=120)[0]
    sparse_episode = _detect(sparse, until_min=120)[0]
    assert clean_episode.signals["light"]["density"] == 1.0
    assert sparse_episode.signals["light"]["density"] < 1.0
    assert sparse_episode.quality < clean_episode.quality
    clean.close()
    sparse.close()


def test_pressure_respects_the_thirty_minute_minimum(tmp_path):
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _fill(conn, range(200), press=1000)
    for minute in range(60, 80):
        conn.execute(
            "UPDATE telemetry_1m SET press_avg = 1003 WHERE bucket_ms = ?",
            (BASE_MS + minute * MINUTE_MS,),
        )
    for minute in range(120, 160):
        conn.execute(
            "UPDATE telemetry_1m SET press_avg = 1003 WHERE bucket_ms = ?",
            (BASE_MS + minute * MINUTE_MS,),
        )
    conn.commit()
    episodes = _detect(
        conn,
        until_min=200,
        specs=[SignalSpec("press", "up", 1, 1800)],
    )
    # The 20-minute rise is below the 30-minute minimum; the 40-minute one
    # is a real episode.
    assert [e.start_ms for e in episodes] == [BASE_MS + 120 * MINUTE_MS]
    assert episodes[0].kind == "pressure_change"
    conn.close()


def test_run_still_open_at_until_is_not_ended(tmp_path):
    """An episode still beyond baseline when the read ends is not finished."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _fill(conn, range(120), light=lambda minute: 0 if minute < 60 else 80)
    episode = _detect(conn, until_min=120)[0]
    assert episode.start_ms == BASE_MS + 60 * MINUTE_MS
    assert episode.end_ms == BASE_MS + 120 * MINUTE_MS
    assert episode.ended is False
    assert episode.truncated is False
    conn.close()


def test_a_plateau_with_no_return_is_capped_and_truncated(tmp_path):
    """A step that never returns must not run forever; the cap closes it."""
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    _fill(conn, range(400), light=lambda minute: 0 if minute < 60 else 80)
    episode = _detect(
        conn,
        until_min=400,
        specs=[SignalSpec("light", "up", 20, 180, 2 * 3600)],
    )[0]
    assert episode.start_ms == BASE_MS + 60 * MINUTE_MS
    assert episode.end_ms - episode.start_ms == 2 * 3600 * 1000
    assert episode.ended is False
    assert episode.truncated is True
    conn.close()


def test_opposite_direction_light_runs_stay_separate(tmp_path):
    """The lights-off step is its own run, never appended to lights-on."""
    days = 2
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(days * 24 * 60):
        minute_of_day = minute % (24 * 60)
        light = 80 if 19 * 60 + 40 <= minute_of_day < 21 * 60 + 10 else 0
        _insert_1m(conn, BASE_MS + minute * MINUTE_MS, light, 12)
    conn.commit()
    episodes = detect_episodes(
        conn,
        since_ms=BASE_MS,
        until_ms=BASE_MS + days * DAY_MS,
        specs=[
            SignalSpec("light", "up", 20, 180),
            SignalSpec("light", "down", 20, 180),
        ],
    )
    ups = [e for e in episodes if e.signals["light"]["delta"] > 0]
    downs = [e for e in episodes if e.signals["light"]["delta"] < 0]
    assert len(ups) == days
    assert len(downs) == days
    assert all(episode.ended for episode in ups)
    assert all(not episode.ended for episode in downs)
    for day, episode in enumerate(ups):
        assert episode.start_ms == (BASE_MS + day * DAY_MS + (19 * 60 + 40) * MINUTE_MS)
        assert episode.end_ms - episode.start_ms == 90 * MINUTE_MS
    conn.close()


def test_continuous_fortnight_detects_one_evening_episode_per_day(tmp_path):
    """Continuous 24h data must not chain a fortnight into one episode.

    Reproduces the merge-blocker: a flat 80 plateau from 19:40 to 21:10 every
    day, light 0 otherwise, with no gaps at all. The lights-off step is the
    end of the up episode, so the up-only default light spec plus the duration
    cap and direction-aware merge must yield one finished episode per evening.
    """
    days = 14
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(days * 24 * 60):
        minute_of_day = minute % (24 * 60)
        light = 80 if 19 * 60 + 40 <= minute_of_day < 21 * 60 + 10 else 0
        _insert_1m(conn, MIDNIGHT_MS + minute * MINUTE_MS, light, 12)
    conn.commit()
    until_ms = MIDNIGHT_MS + days * DAY_MS
    episodes = detect_episodes(conn, since_ms=MIDNIGHT_MS, until_ms=until_ms)

    assert len(episodes) == days
    assert all(episode.kind == "light_step" for episode in episodes)
    assert all(episode.signals["light"]["delta"] > 0 for episode in episodes)
    assert all(episode.ended for episode in episodes)
    assert all(not episode.truncated for episode in episodes)

    expected_onsets = [
        MIDNIGHT_MS + day * DAY_MS + (19 * 60 + 40) * MINUTE_MS for day in range(days)
    ]
    assert [episode.start_ms for episode in episodes] == expected_onsets
    durations = [episode.end_ms - episode.start_ms for episode in episodes]
    assert all(85 * MINUTE_MS <= duration <= 95 * MINUTE_MS for duration in durations)
    # No episode may approach the 8h light cap, let alone span days.
    assert max(durations) < 8 * 60 * MINUTE_MS

    candidates = cluster_episodes(episodes, now_ms=until_ms, timezone="UTC")
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.occurrence_count == days
    variant = candidate.signature["variants"][0]
    assert variant["time_of_day"]["median_local"] == "19:40"
    conn.close()


def test_secondary_temp_run_does_not_open_the_light_episode(tmp_path):
    """A capped secondary signal must not poison the primary's completion.

    Continuous 14-day data: light 80 from 19:40 to 21:10, plus a 0.7 C temp
    drop at 21:10 that holds overnight. The temp run merges into the light
    episode and is truncated by its 4h cap, but the light run is the primary
    and ended, so the episode stays closed and still clusters.
    """
    days = 14
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(days * 24 * 60):
        minute_of_day = minute % (24 * 60)
        light = 80 if 19 * 60 + 40 <= minute_of_day < 21 * 60 + 10 else 0
        warm = 9 * 60 <= minute_of_day < 21 * 60 + 10
        _insert_room(
            conn,
            MIDNIGHT_MS + minute * MINUTE_MS,
            light=light,
            sound=12,
            temp=27.0 if warm else 26.3,
        )
    conn.commit()
    until_ms = MIDNIGHT_MS + days * DAY_MS
    episodes = detect_episodes(conn, since_ms=MIDNIGHT_MS, until_ms=until_ms)

    light_episodes = [
        episode for episode in episodes if episode.kind == "light_step"
    ]
    assert len(light_episodes) == days
    assert all(episode.ended is True for episode in light_episodes)
    assert all(episode.truncated is False for episode in light_episodes)
    # The temp step did merge, and it is the open/truncated one.
    assert all("temp" in episode.signals for episode in light_episodes)
    assert all(episode.signals["temp"]["delta"] < 0 for episode in light_episodes)

    # What the service clusters: only episodes whose primary run completed.
    closed = [
        episode
        for episode in episodes
        if episode.ended and not episode.truncated
    ]
    assert closed == light_episodes
    candidates = cluster_episodes(closed, now_ms=until_ms, timezone="UTC")
    assert len(candidates) == 1
    assert candidates[0].kind == "light_step"
    assert candidates[0].occurrence_count == days
    variant = candidates[0].signature["variants"][0]
    assert variant["time_of_day"]["median_local"] == "19:40"
    conn.close()


def test_a_six_hour_light_session_ends_and_becomes_a_candidate(tmp_path):
    """An eight-hour cap must not truncate a genuine 17:00-23:00 session."""
    days = 5
    conn = connect_telemetry_db(tmp_path / "telemetry.db")
    ensure_telemetry_schema(conn)
    for minute in range(days * 24 * 60):
        minute_of_day = minute % (24 * 60)
        light = 80 if 17 * 60 <= minute_of_day < 23 * 60 else 0
        _insert_1m(conn, MIDNIGHT_MS + minute * MINUTE_MS, light, 12)
    conn.commit()
    until_ms = MIDNIGHT_MS + days * DAY_MS
    episodes = detect_episodes(conn, since_ms=MIDNIGHT_MS, until_ms=until_ms)

    assert len(episodes) == days
    assert all(episode.kind == "light_step" for episode in episodes)
    assert all(episode.ended is True for episode in episodes)
    assert all(episode.truncated is False for episode in episodes)
    assert all(
        episode.end_ms - episode.start_ms == 6 * 60 * MINUTE_MS
        for episode in episodes
    )

    candidates = cluster_episodes(episodes, now_ms=until_ms, timezone="UTC")
    assert len(candidates) == 1
    assert candidates[0].occurrence_count == days
    variant = candidates[0].signature["variants"][0]
    assert variant["time_of_day"]["median_local"] == "17:00"
    conn.close()
