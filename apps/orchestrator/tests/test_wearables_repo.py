"""Repository unit tests for wearable sessions, chunks, inventories, and commands."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.auth.pairing import PairingService
from app.db.connection import connect_db, run_migrations
from app.db.migrations import discover_migrations
from app.db.repositories.users import UserRepo
from app.modules.wearables.repo import (
    WearableAnalyticsRepo,
    WearableAudioRepo,
    WearableChunkRepo,
    WearableCommandRepo,
    WearableConfigRepo,
    WearableConflictError,
    WearableInventoryRepo,
    WearableNotFoundError,
    WearableSessionRepo,
)
from app.modules.wearables.config import CONFIG_SPEC, config_sha256, default_config


def _seed_user_device(db, user_id: str, device_name: str = "watch-a") -> str:
    if UserRepo(db).get(user_id) is None:
        UserRepo(db).create(user_id, user_id=user_id)
    service = PairingService(db)
    return service.exchange(service.create_code(user_id), device_name).device_id


def _create_session(
    db, session_id: str, *, user_id: str = "u1", device_id: str | None = None
) -> str:
    dev = device_id or _seed_user_device(db, user_id)
    WearableSessionRepo(db).create(
        session_id=session_id,
        user_id=user_id,
        device_id=dev,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="survey",
        started_at="2026-12-08T11:00:00+00:00",
        tz_offset_min=0,
        anchor_utc_ms=1000,
        anchor_elapsed_ns=2000,
        streams=["ppg_raw"],
        manifest={},
    )
    return dev


def test_session_create_idempotent_and_conflict(db):
    dev_a = _seed_user_device(db, "u1")
    dev_b = _seed_user_device(db, "u2")
    repo = WearableSessionRepo(db)

    sess, created = repo.create(
        session_id="ws_001",
        user_id="u1",
        device_id=dev_a,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="test/fp:9",
        os_sdk=28,
        profile="motion_basic",
        started_at="2026-12-08T10:00:00+00:00",
        tz_offset_min=330,
        anchor_utc_ms=1765188000000,
        anchor_elapsed_ns=123456789,
        streams=["accelerometer", "gyroscope"],
        manifest={"notes": "initial"},
        battery_start=85,
    )
    assert created is True
    assert sess.status == "recording"

    # Identical replay is idempotent
    replay, created2 = repo.create(
        session_id="ws_001",
        user_id="u1",
        device_id=dev_a,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="test/fp:9",
        os_sdk=28,
        profile="motion_basic",
        started_at="2026-12-08T10:00:00+00:00",
        tz_offset_min=330,
        anchor_utc_ms=1765188000000,
        anchor_elapsed_ns=123456789,
        streams=["accelerometer", "gyroscope"],
        manifest={"notes": "initial"},
        battery_start=85,
    )
    assert created2 is False
    assert replay.id == sess.id

    # Cross-user lookup/create returns not-found
    assert repo.get("ws_001", "u2") is None
    with pytest.raises(WearableNotFoundError):
        repo.create(
            session_id="ws_001",
            user_id="u2",
            device_id=dev_b,
            device_pseudonym="wear-edge-02",
            schema_version=1,
            app_version="0.1.0",
            firmware_fingerprint="test/fp:9",
            os_sdk=28,
            profile="motion_basic",
            started_at="2026-12-08T10:00:00+00:00",
            tz_offset_min=330,
            anchor_utc_ms=1765188000000,
            anchor_elapsed_ns=123456789,
            streams=["accelerometer", "gyroscope"],
            manifest={},
        )

    # Stream-list drift on replay refreshes descriptive metadata (no conflict):
    # the watch legitimately patches burst streams in after registration.
    drifted, created3 = repo.create(
        session_id="ws_001",
        user_id="u1",
        device_id=dev_a,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="test/fp:9",
        os_sdk=28,
        profile="motion_basic",
        started_at="2026-12-08T10:00:00+00:00",
        tz_offset_min=330,
        anchor_utc_ms=1765188000000,
        anchor_elapsed_ns=123456789,
        streams=["accelerometer", "gyroscope", "ppg_raw"],
        manifest={"notes": "burst-patched"},
        battery_start=85,
    )
    assert created3 is False
    assert drifted.streams == ["accelerometer", "gyroscope", "ppg_raw"]
    assert drifted.manifest.get("notes") == "burst-patched"

    # Different identity fields for same session_id -> conflict
    with pytest.raises(WearableConflictError):
        repo.create(
            session_id="ws_001",
            user_id="u1",
            device_id=dev_a,
            device_pseudonym="wear-edge-01",
            schema_version=1,
            app_version="0.1.0",
            firmware_fingerprint="test/fp:9",
            os_sdk=28,
            profile="motion_basic",
            started_at="2026-12-08T11:00:00+00:00",
            tz_offset_min=330,
            anchor_utc_ms=1765188000000,
            anchor_elapsed_ns=123456789,
            streams=["accelerometer"],
            manifest={},
        )


def test_chunk_idempotency_and_conflicts(db):
    dev = _seed_user_device(db, "u1")
    srepo = WearableSessionRepo(db)
    crepo = WearableChunkRepo(db)

    srepo.create(
        session_id="ws_002",
        user_id="u1",
        device_id=dev,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="survey",
        started_at="2026-12-08T11:00:00+00:00",
        tz_offset_min=0,
        anchor_utc_ms=1000,
        anchor_elapsed_ns=2000,
        streams=["ppg_raw"],
        manifest={},
    )

    sha_a = "a" * 64
    chunk, created = crepo.add(
        session_id="ws_002",
        chunk_id="chk_000",
        user_id="u1",
        stream="ppg_raw",
        sequence=0,
        sample_count=100,
        byte_size=400,
        uncompressed_bytes=1200,
        sha256=sha_a,
        first_elapsed_ns=10,
        last_elapsed_ns=1000,
        first_utc_ms=1000,
        last_utc_ms=2000,
        rel_path="u/ws_002/ppg_raw/chk_000.ndjson.gz",
    )
    assert created is True
    assert chunk.chunk_id == "chk_000"

    # Replay same chunk_id + sha + stream + seq -> duplicate
    dup, created2 = crepo.add(
        session_id="ws_002",
        chunk_id="chk_000",
        user_id="u1",
        stream="ppg_raw",
        sequence=0,
        sample_count=100,
        byte_size=400,
        uncompressed_bytes=1200,
        sha256=sha_a,
        first_elapsed_ns=10,
        last_elapsed_ns=1000,
        first_utc_ms=1000,
        last_utc_ms=2000,
        rel_path="u/ws_002/ppg_raw/chk_000.ndjson.gz",
    )
    assert created2 is False
    assert dup.sha256 == sha_a

    # Same chunk_id + different SHA -> conflict
    with pytest.raises(WearableConflictError):
        crepo.add(
            session_id="ws_002",
            chunk_id="chk_000",
            user_id="u1",
            stream="ppg_raw",
            sequence=0,
            sample_count=100,
            byte_size=400,
            uncompressed_bytes=1200,
            sha256="b" * 64,
            first_elapsed_ns=10,
            last_elapsed_ns=1000,
            first_utc_ms=1000,
            last_utc_ms=2000,
            rel_path="u/ws_002/ppg_raw/chk_000.ndjson.gz",
        )

    # Different chunk_id + same (stream, sequence) -> conflict
    with pytest.raises(WearableConflictError):
        crepo.add(
            session_id="ws_002",
            chunk_id="chk_other",
            user_id="u1",
            stream="ppg_raw",
            sequence=0,
            sample_count=100,
            byte_size=400,
            uncompressed_bytes=1200,
            sha256=sha_a,
            first_elapsed_ns=10,
            last_elapsed_ns=1000,
            first_utc_ms=1000,
            last_utc_ms=2000,
            rel_path="u/ws_002/ppg_raw/chk_other.ndjson.gz",
        )


def test_inventory_and_command_queue_lifecycle(db):
    dev = _seed_user_device(db, "u1")
    inv_repo = WearableInventoryRepo(db)
    saved = inv_repo.upsert(
        device_id=dev,
        user_id="u1",
        inventory={"sdk": 28, "sensors": [{"type": 1, "name": "accel"}]},
    )
    assert saved["device_id"] == dev
    loaded = inv_repo.get(dev, "u1")
    assert loaded is not None
    assert loaded["inventory"]["sdk"] == 28
    assert inv_repo.get(dev, "u2") is None

    cmd_repo = WearableCommandRepo(db)
    with pytest.raises(ValueError):
        cmd_repo.enqueue(user_id="u1", device_id=dev, action="run_shell")

    cmd = cmd_repo.enqueue(
        user_id="u1",
        device_id=dev,
        action="haptic_pattern",
        parameters={"pattern_id": "ack_short"},
        ttl_sec=60,
    )
    assert cmd.sequence == 1
    assert cmd.status == "pending"

    polled = cmd_repo.poll_pending(device_id=dev, user_id="u1", after_sequence=0)
    assert [c.id for c in polled] == [cmd.id]

    acked = cmd_repo.ack(
        command_id=cmd.id,
        device_id=dev,
        user_id="u1",
        accepted=True,
        result={"executed": True},
    )
    assert acked.status == "acked"
    assert cmd_repo.poll_pending(device_id=dev, user_id="u1", after_sequence=0) == []

    # Expired command becomes 'expired' when polled
    past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat(timespec="seconds")
    cmd2 = cmd_repo.enqueue(
        user_id="u1", device_id=dev, action="dismiss_prompt", ttl_sec=30
    )
    db.execute(
        "UPDATE wearable_commands SET expires_at = ? WHERE id = ?", (past, cmd2.id)
    )
    db.commit()
    assert cmd_repo.poll_pending(device_id=dev, user_id="u1", after_sequence=0) == []
    with pytest.raises(WearableConflictError):
        cmd_repo.ack(command_id=cmd2.id, device_id=dev, user_id="u1", accepted=True)


def test_set_config_parameters_are_allowlisted(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableCommandRepo(db)

    cmd = repo.enqueue(
        user_id="u1",
        device_id=dev,
        action="set_config",
        parameters={
            "sync_interval_min": 30,
            "ppg_burst_interval_min": 0,
            "eco_store_and_forward": False,
            "active_poll_enabled": True,
            "haptics_muted": True,
            "profile": "eco_continuous",
        },
    )
    assert cmd.action == "set_config"

    # 0 means manual sync only and is explicitly allowed.
    manual = repo.enqueue(
        user_id="u1",
        device_id=dev,
        action="set_config",
        parameters={"sync_interval_min": 0},
    )
    assert manual.parameters == {"sync_interval_min": 0}

    for bad in (
        {"sync_interval_min": -1},
        {"sync_interval_min": 181},
        {"sync_interval_min": 5},  # radio intervals are 0 or 15..180, never 1..14
        {"sync_interval_min": 14},
        {"sync_interval_min": True},  # bool must not pass as an int
        {"ppg_burst_interval_min": -1},
        {"ppg_burst_interval_min": 121},
        {"eco_store_and_forward": "true"},
        {"active_poll_enabled": 1},
        {"haptics_muted": None},
        {"profile": "root_shell"},
        {"reboot_now": True},
    ):
        with pytest.raises(ValueError):
            repo.enqueue(
                user_id="u1", device_id=dev, action="set_config", parameters=bad
            )


def _rebuild_wearable_commands_with_legacy_check(conn: sqlite3.Connection) -> None:
    """Regress wearable_commands to the CHECK shipped before set_config."""
    rows = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, user_id, device_id, sequence, action, parameters_json, "
            "issued_at, expires_at, status, result_json, acked_at "
            "FROM wearable_commands"
        )
    ]
    conn.executescript(
        """
        DROP TABLE wearable_commands;
        CREATE TABLE wearable_commands (
            id              TEXT PRIMARY KEY,
            user_id         TEXT NOT NULL REFERENCES users(id),
            device_id       TEXT NOT NULL REFERENCES devices(id),
            sequence        INTEGER NOT NULL,
            action          TEXT NOT NULL
                            CHECK (action IN ('haptic_pattern','show_prompt','dismiss_prompt','stop_session')),
            parameters_json TEXT NOT NULL DEFAULT '{}',
            issued_at       TEXT NOT NULL,
            expires_at      TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending','acked','rejected','expired')),
            result_json     TEXT,
            acked_at        TEXT,
            UNIQUE (device_id, sequence)
        );
        CREATE INDEX idx_wearable_commands_device_seq
            ON wearable_commands(device_id, status, sequence);
        """
    )
    conn.executemany(
        "INSERT INTO wearable_commands (id, user_id, device_id, sequence, action, "
        "parameters_json, issued_at, expires_at, status, result_json, acked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


def test_migration_0027_upgrades_legacy_command_check(tmp_path):
    """An existing DB stuck on the old CHECK accepts set_config after upgrade."""
    conn = connect_db(tmp_path / "upgrade.db")
    try:
        run_migrations(conn)
        dev = _seed_user_device(conn, "u1")
        repo = WearableCommandRepo(conn)
        old_cmd = repo.enqueue(
            user_id="u1",
            device_id=dev,
            action="haptic_pattern",
            parameters={"pattern_id": "ack_short"},
        )

        # Simulate a database that applied the original 0025: legacy CHECK and
        # schema_version rolled back to just before the rebuild migration.
        rebuild = next(
            m
            for m in discover_migrations()
            if m.path.name.endswith("_wearable_commands_set_config.sql")
        )
        _rebuild_wearable_commands_with_legacy_check(conn)
        conn.execute("DELETE FROM schema_version WHERE version >= ?", (rebuild.version,))
        conn.commit()

        # The legacy schema really does reject set_config (this was the bug).
        with pytest.raises(sqlite3.IntegrityError):
            repo.enqueue(
                user_id="u1",
                device_id=dev,
                action="set_config",
                parameters={"sync_interval_min": 60},
            )

        run_migrations(conn)

        # Existing rows survived the rebuild and set_config is now accepted.
        survived = conn.execute(
            "SELECT action, status FROM wearable_commands WHERE id = ?",
            (old_cmd.id,),
        ).fetchone()
        assert survived is not None
        assert survived["action"] == "haptic_pattern"
        assert survived["status"] == "pending"
        new_cmd = repo.enqueue(
            user_id="u1",
            device_id=dev,
            action="set_config",
            parameters={"sync_interval_min": 60},
        )
        assert new_cmd.action == "set_config"
    finally:
        conn.close()


def test_audio_repo_scopes_reads_and_rejects_cross_user_ids(db):
    dev_a = _seed_user_device(db, "u1")
    dev_b = _seed_user_device(db, "u2")
    WearableSessionRepo(db).create(
        session_id="ws_audio_1",
        user_id="u1",
        device_id=dev_a,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.1.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="survey",
        started_at="2026-12-08T11:00:00+00:00",
        tz_offset_min=0,
        anchor_utc_ms=1000,
        anchor_elapsed_ns=2000,
        streams=[],
        manifest={},
    )
    repo = WearableAudioRepo(db)
    clip, created = repo.add(
        clip_id="clip_shared",
        user_id="u1",
        device_id=dev_a,
        session_id="ws_audio_1",
        duration_ms=100,
        sample_rate=16000,
        byte_size=44,
        sha256="a" * 64,
        rel_path="u1/audio/clip_shared.wav",
    )
    assert created is True
    assert clip["user_id"] == "u1"

    # Reads are user-scoped.
    assert repo.get("clip_shared", "u2") is None
    assert repo.list_for_user("u2") == []

    # A foreign owner of the global id is a conflict, never a returned row.
    with pytest.raises(WearableConflictError):
        repo.add(
            clip_id="clip_shared",
            user_id="u2",
            device_id=dev_b,
            session_id=None,
            duration_ms=100,
            sample_rate=16000,
            byte_size=44,
            sha256="b" * 64,
            rel_path="u2/audio/clip_shared.wav",
        )
    with pytest.raises(WearableConflictError):
        repo.check_upload(clip_id="clip_shared", user_id="u2", sha256="b" * 64)

    # Owner replay is idempotent; different content under the same id conflicts.
    replay, created2 = repo.add(
        clip_id="clip_shared",
        user_id="u1",
        device_id=dev_a,
        session_id="ws_audio_1",
        duration_ms=100,
        sample_rate=16000,
        byte_size=44,
        sha256="a" * 64,
        rel_path="u1/audio/clip_shared.wav",
    )
    assert created2 is False
    assert replay["id"] == "clip_shared"
    assert repo.check_upload(clip_id="clip_shared", user_id="u1", sha256="a" * 64) == clip
    with pytest.raises(WearableConflictError):
        repo.add(
            clip_id="clip_shared",
            user_id="u1",
            device_id=dev_a,
            session_id="ws_audio_1",
            duration_ms=100,
            sample_rate=16000,
            byte_size=44,
            sha256="b" * 64,
            rel_path="u1/audio/clip_shared.wav",
        )

    # A clip may only reference a session owned by the same user.
    with pytest.raises(WearableNotFoundError):
        repo.add(
            clip_id="clip_foreign_session",
            user_id="u2",
            device_id=dev_b,
            session_id="ws_audio_1",
            duration_ms=100,
            sample_rate=16000,
            byte_size=44,
            sha256="c" * 64,
            rel_path="u2/audio/clip_foreign_session.wav",
        )


def test_chunk_add_rejected_after_session_sealed(db):
    """The repository re-checks status so a chunk racing /complete cannot land."""
    _create_session(db, "ws_sealed_repo")
    srepo = WearableSessionRepo(db)
    srepo.complete(
        session_id="ws_sealed_repo",
        user_id="u1",
        ended_at="2026-12-08T12:00:00+00:00",
        status="completed",
        observed={},
    )
    with pytest.raises(WearableConflictError):
        WearableChunkRepo(db).add(
            session_id="ws_sealed_repo",
            chunk_id="chk_late",
            user_id="u1",
            stream="ppg_raw",
            sequence=0,
            sample_count=10,
            byte_size=100,
            uncompressed_bytes=200,
            sha256="a" * 64,
            first_elapsed_ns=None,
            last_elapsed_ns=None,
            first_utc_ms=None,
            last_utc_ms=None,
            rel_path="u/ws_sealed_repo/ppg_raw/chk_late.ndjson.gz",
        )


def test_analytics_upsert_never_downgrades_chunk_count(db):
    _create_session(db, "ws_analytics")
    repo = WearableAnalyticsRepo(db)

    def _analysis(chunk_count: int, hr: float, computed_at: str) -> dict:
        return {
            "session_id": "ws_analytics",
            "computed_at": computed_at,
            "chunk_count": chunk_count,
            "hr_bpm_est": hr,
            "ibi_count": 0,
            "marker_count": 0,
        }

    newer = _analysis(2, 70.0, "2026-12-08T12:00:10+00:00")
    assert repo.upsert(user_id="u1", analysis=newer) is True

    # A concurrent computation over fewer chunks finished later; it must lose.
    older = _analysis(1, 50.0, "2026-12-08T12:00:20+00:00")
    assert repo.upsert(user_id="u1", analysis=older) is False
    stored = repo.get("ws_analytics", "u1")
    assert stored["chunk_count"] == 2
    assert stored["hr_bpm_est"] == 70.0

    # Equal chunk count is a legitimate re-run over the same inputs: refresh.
    same = _analysis(2, 72.0, "2026-12-08T12:00:30+00:00")
    assert repo.upsert(user_id="u1", analysis=same) is True
    assert repo.get("ws_analytics", "u1")["hr_bpm_est"] == 72.0

    # A snapshot over more chunks always wins.
    latest = _analysis(3, 75.0, "2026-12-08T12:00:40+00:00")
    assert repo.upsert(user_id="u1", analysis=latest) is True
    assert repo.get("ws_analytics", "u1")["chunk_count"] == 3


def test_command_ack_past_expires_at_is_accepted_until_polled(db):
    """TTL is lazy: ack accepts a pending command even after expires_at.

    A watch that executed a command just before its TTL lapsed may ack after
    expires_at; only a poll marks the row expired. This pins that semantics.
    """
    dev = _seed_user_device(db, "u1")
    repo = WearableCommandRepo(db)
    cmd = repo.enqueue(
        user_id="u1", device_id=dev, action="dismiss_prompt", ttl_sec=30
    )
    past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat(timespec="seconds")
    db.execute("UPDATE wearable_commands SET expires_at = ? WHERE id = ?", (past, cmd.id))
    db.commit()

    acked = repo.ack(
        command_id=cmd.id, device_id=dev, user_id="u1", accepted=True
    )
    assert acked.status == "acked"

    # Once a poll has lazily expired the row, the same ack is refused.
    cmd2 = repo.enqueue(
        user_id="u1", device_id=dev, action="dismiss_prompt", ttl_sec=30
    )
    db.execute(
        "UPDATE wearable_commands SET expires_at = ? WHERE id = ?", (past, cmd2.id)
    )
    db.commit()
    assert repo.poll_pending(device_id=dev, user_id="u1", after_sequence=0) == []
    with pytest.raises(WearableConflictError):
        repo.ack(command_id=cmd2.id, device_id=dev, user_id="u1", accepted=True)


def test_config_seed_defaults_match_current_behaviour(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)

    seeded = repo.ensure_seeded(user_id="u1", device_id=dev)
    assert seeded.desired_revision == 1
    assert seeded.desired_schema == 1
    assert seeded.ack_status == "pending"
    assert seeded.applied_revision is None
    assert seeded.min_app_version_code == 4

    desired = seeded.desired_config
    assert desired == default_config()
    assert desired["profile"] == "eco_continuous"
    assert desired["sync_interval_min"] == 0
    assert desired["ppg_burst_interval_min"] == 15
    assert desired["ppg_burst_duration_sec"] == 15
    assert desired["heart_rate_enabled"] is True
    assert desired["ppg_raw_enabled"] is True
    assert desired["ppg_burst_enabled"] is True
    assert desired["ppg_burst_include_hr"] is False
    assert desired["fifo_batching_enabled"] is True
    assert desired["accel_enabled"] is True
    assert desired["accel_period_us"] == 40_000
    assert desired["accel_fifo_latency_us"] == 120_000_000
    assert desired["step_counter_enabled"] is True
    assert desired["step_fifo_latency_us"] == 60_000_000
    assert desired["offbody_enabled"] is True
    assert desired["wrist_gating_enabled"] is True
    assert desired["wrist_off_readings_to_confirm"] == 2
    assert desired["wrist_off_confirm_sec"] == 60
    assert desired["wrist_on_readings_to_confirm"] == 3
    # Default moved 1 -> 3 for wrist-on symmetry; bounds unchanged.
    assert CONFIG_SPEC["wrist_on_readings_to_confirm"].default == 3
    assert CONFIG_SPEC["wrist_on_readings_to_confirm"].minimum == 1
    assert CONFIG_SPEC["wrist_on_readings_to_confirm"].maximum == 10
    assert desired["wrist_check_interval_min"] == 10
    assert desired["command_poll_interval_min"] == 0
    assert desired["eco_store_and_forward"] is True
    assert desired["haptics_muted"] is False
    assert desired["location_enabled"] is False
    assert desired["battery_saver_enabled"] is True
    assert desired["battery_low_pct"] == 15
    assert desired["battery_critical_pct"] == 8
    assert desired["storage_min_free_mb"] == 50
    assert desired["chunk_max_duration_sec"] == 0
    assert desired["solo_hr_burst_enabled"] is True
    assert desired["solo_hr_burst_interval_min"] == 120
    assert desired["solo_hr_burst_duration_sec"] == 15
    assert desired["solo_hr_interleave_after_ppg"] is False
    assert desired["pressure_period_us"] == 2_000_000
    assert desired["ppg_period_us"] == 20_000
    assert desired["light_period_us"] == 1_000_000
    assert desired["pressure_motion_gated"] is True
    assert desired["analysis_hr_enabled"] is True
    assert desired["analysis_hrv_enabled"] is True
    assert desired["analysis_activity_enabled"] is True
    assert desired["analysis_steps_enabled"] is True
    assert desired["analysis_sleep_enabled"] is False
    assert desired["analysis_respiration_enabled"] is False
    assert desired["analysis_energy_enabled"] is False
    assert desired["retention_days"] == 0
    assert desired["timezone"] is None

    # Re-seeding is idempotent and writes exactly one seed history row.
    again = repo.ensure_seeded(user_id="u1", device_id=dev)
    assert again.desired_revision == 1
    history = repo.history(user_id="u1", device_id=dev)
    assert [h.revision for h in history] == [1]
    assert history[0].source == "seed"

    # Unknown app version: all capture keys included, nothing unsupported.
    effective = repo.get_effective("u1", dev)
    assert effective["config_revision"] == 1
    assert effective["config_schema"] == 1
    assert effective["unsupported_keys"] == []
    assert effective["config"]["accel_enabled"] is True
    # Server-scope keys never reach the watch envelope.
    assert "analysis_sleep_enabled" not in effective["config"]
    assert "retention_days" not in effective["config"]
    assert effective["config_sha256"] == config_sha256(effective["config"])


def test_config_put_bumps_revision_history_and_noop(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)

    updated = repo.put(
        user_id="u1",
        device_id=dev,
        overrides={
            "sync_interval_min": 30,
            "accel_period_us": 20_000,
            "accel_fifo_latency_us": 60_000_000,
        },
        base_revision=1,
    )
    assert updated.desired_revision == 2
    assert updated.ack_status == "pending"
    assert updated.desired_config["sync_interval_min"] == 30
    assert updated.desired_config["accel_period_us"] == 20_000
    assert updated.desired_config["ppg_burst_interval_min"] == 15  # untouched default
    assert updated.overrides["sync_interval_min"] == 30

    history = repo.history(user_id="u1", device_id=dev)
    assert [h.revision for h in history] == [2, 1]
    assert history[0].source == "api"
    assert history[0].changed_keys == ["accel_fifo_latency_us", "accel_period_us", "sync_interval_min"]
    assert history[0].config["sync_interval_min"] == 30

    # Identical PUT (same effective values) is a no-op: no bump, no history.
    noop = repo.put(
        user_id="u1",
        device_id=dev,
        overrides={
            "sync_interval_min": 30,
            "accel_period_us": 20_000,
            "accel_fifo_latency_us": 60_000_000,
        },
        base_revision=2,
    )
    assert noop.desired_revision == 2
    assert noop.updated_at == updated.updated_at
    assert [h.revision for h in repo.history(user_id="u1", device_id=dev)] == [2, 1]

    # Stale base_revision conflicts.
    with pytest.raises(WearableConflictError):
        repo.put(
            user_id="u1",
            device_id=dev,
            overrides={"sync_interval_min": 60},
            base_revision=1,
        )
    assert repo.get(user_id="u1", device_id=dev).desired_revision == 2


def test_config_put_rejects_invalid_and_guardrail_values(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)

    for bad in (
        {"reboot_now": True},  # unknown key
        {"sync_interval_min": True},  # bool is not an int
        {"accel_enabled": 1},  # int is not a bool
        {"accel_period_us": 5},  # below spec minimum
        {"battery_low_pct": 101},  # above spec maximum
        {"profile": "root_shell"},
        {"timezone": 123},
        {"timezone": "not a zone"},
    ):
        with pytest.raises(ValueError):
            repo.put(user_id="u1", device_id=dev, overrides=bad)

    for guardrail in (
        {"battery_critical_pct": 15},  # must stay below battery_low_pct (15)
        {"battery_low_pct": 8},  # merged critical (8) is not < low (8)
        {"sync_interval_min": 5},  # radio: 0 or 15..180
        {"sync_interval_min": 14},
        {"command_poll_interval_min": 10},
        {"ppg_burst_duration_sec": 200},  # 200s/15min = 22% duty > 10%
        {"accel_fifo_latency_us": 200_000_000},  # 5000 events at 40ms period
        {"accel_enabled": False, "step_counter_enabled": False},
    ):
        with pytest.raises(ValueError):
            repo.put(user_id="u1", device_id=dev, overrides=guardrail)

    # Nothing landed: still at the seeded revision with one history row.
    assert repo.get(user_id="u1", device_id=dev).desired_revision == 1
    assert len(repo.history(user_id="u1", device_id=dev)) == 1

    # Valid edge values pass: manual sync, duty exactly at the cap boundary
    # (60s per 10 min = 10% duty, allowed; 60s is the spec maximum).
    ok = repo.put(
        user_id="u1",
        device_id=dev,
        overrides={
            "sync_interval_min": 0,
            "ppg_burst_duration_sec": 60,
            "ppg_burst_interval_min": 10,
        },
    )
    assert ok.desired_revision == 2


def test_config_spec_ranges_match_watch_clamps(db):
    """Server spec narrowed to the watch clamps (desired == applied)."""
    assert CONFIG_SPEC["storage_min_free_mb"].minimum == 50
    assert CONFIG_SPEC["storage_min_free_mb"].maximum == 500
    assert CONFIG_SPEC["storage_min_free_mb"].default == 50
    assert CONFIG_SPEC["ppg_burst_duration_sec"].minimum == 5
    assert CONFIG_SPEC["ppg_burst_duration_sec"].maximum == 60
    assert CONFIG_SPEC["ppg_burst_duration_sec"].default == 15
    chunk = CONFIG_SPEC["chunk_max_duration_sec"]
    assert chunk.default == 0
    assert chunk.allow_zero is True
    assert chunk.minimum == 10
    assert chunk.maximum == 600

    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)

    for bad in (
        {"storage_min_free_mb": 49},
        {"storage_min_free_mb": 501},
        {"ppg_burst_duration_sec": 4},
        {"ppg_burst_duration_sec": 61},
        {"chunk_max_duration_sec": 5},
        {"chunk_max_duration_sec": 9},
        {"chunk_max_duration_sec": 601},
        {"chunk_max_duration_sec": -1},
    ):
        with pytest.raises(ValueError):
            repo.put(user_id="u1", device_id=dev, overrides=bad)
    assert repo.get(user_id="u1", device_id=dev).desired_revision == 1

    # Boundary values pass (each PUT changes the effective config).
    for good in (
        {"storage_min_free_mb": 50},
        {"storage_min_free_mb": 500},
        {"chunk_max_duration_sec": 10},
        {"chunk_max_duration_sec": 600},
        {"chunk_max_duration_sec": 0},
        {"ppg_burst_duration_sec": 5},
        {"ppg_burst_duration_sec": 60},
    ):
        repo.put(user_id="u1", device_id=dev, overrides=good)


def test_config_ack_idempotent_and_pending_restart(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)
    repo.put(user_id="u1", device_id=dev, overrides={"sync_interval_min": 30})

    acked = repo.ack(
        user_id="u1",
        device_id=dev,
        revision=2,
        ack_status="applied",
        applied_config={"sync_interval_min": 30},
        detail={"applied": ["sync_interval_min"]},
    )
    assert acked.ack_status == "applied"
    assert acked.applied_revision == 2
    assert acked.applied_config == {"sync_interval_min": 30}
    assert acked.ack_detail == {"applied": ["sync_interval_min"]}
    assert acked.last_ack_at is not None

    # Idempotent replay: same outcome/revision returns the stored row.
    replay = repo.ack(
        user_id="u1",
        device_id=dev,
        revision=2,
        ack_status="applied",
        applied_config={"sync_interval_min": 30},
        detail={"applied": ["sync_interval_min"]},
    )
    assert replay.last_ack_at == acked.last_ack_at

    # Conflicting outcome for the already-applied revision conflicts.
    with pytest.raises(WearableConflictError):
        repo.ack(user_id="u1", device_id=dev, revision=2, ack_status="rejected")

    # pending_restart defers without advancing applied_revision.
    repo.put(user_id="u1", device_id=dev, overrides={"accel_period_us": 20_000, "accel_fifo_latency_us": 60_000_000})
    deferred = repo.ack(
        user_id="u1", device_id=dev, revision=3, ack_status="pending_restart"
    )
    assert deferred.ack_status == "pending_restart"
    assert deferred.applied_revision == 2
    replay_deferred = repo.ack(
        user_id="u1", device_id=dev, revision=3, ack_status="pending_restart"
    )
    assert replay_deferred.last_ack_at == deferred.last_ack_at

    with pytest.raises(ValueError):
        repo.ack(user_id="u1", device_id=dev, revision=3, ack_status="pending")
    with pytest.raises(WearableConflictError):
        repo.ack(user_id="u1", device_id=dev, revision=99, ack_status="applied")


def test_config_ownership_foreign_and_revoked_devices(db):
    dev_a = _seed_user_device(db, "u1")
    dev_b = _seed_user_device(db, "u2")
    repo = WearableConfigRepo(db)

    with pytest.raises(WearableNotFoundError):
        repo.get_effective("u1", dev_b)
    with pytest.raises(WearableNotFoundError):
        repo.put(user_id="u1", device_id=dev_b, overrides={"sync_interval_min": 30})
    with pytest.raises(WearableNotFoundError):
        repo.ack(user_id="u1", device_id=dev_b, revision=1, ack_status="applied")
    with pytest.raises(WearableNotFoundError):
        repo.history(user_id="u1", device_id=dev_b)
    with pytest.raises(WearableNotFoundError):
        repo.get_effective("u1", "dev_missing")

    # Revoked devices are invisible too.
    db.execute("UPDATE devices SET revoked_at = ? WHERE id = ?", ("2026-12-10T00:00:00+00:00", dev_a))
    db.commit()
    with pytest.raises(WearableNotFoundError):
        repo.get_effective("u1", dev_a)


def test_config_filters_keys_by_last_reported_app_version(db):
    dev = _seed_user_device(db, "u1")
    WearableSessionRepo(db).create(
        session_id="ws_cfg_version",
        user_id="u1",
        device_id=dev,
        device_pseudonym="wear-edge-01",
        schema_version=1,
        app_version="0.3.0",
        firmware_fingerprint="fp",
        os_sdk=28,
        profile="eco_continuous",
        started_at="2026-12-08T11:00:00+00:00",
        tz_offset_min=0,
        anchor_utc_ms=1000,
        anchor_elapsed_ns=2000,
        streams=[],
        manifest={},
    )
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)

    # 0.3.0 determinably predates the generic transport: legacy keys remain,
    # 0.4-only capture keys are filtered with an explicit unsupported list.
    effective = repo.get_effective("u1", dev)
    assert effective["app_version_code"] == 3
    assert "sync_interval_min" in effective["config"]
    assert "profile" in effective["config"]
    assert "accel_enabled" not in effective["config"]
    assert "accel_enabled" in effective["unsupported_keys"]
    assert "sync_interval_min" not in effective["unsupported_keys"]
    assert effective["config_sha256"] == config_sha256(effective["config"])

    # An explicit version override wins over the last-reported one.
    v4 = repo.get_effective("u1", dev, app_version_code=4)
    assert "accel_enabled" in v4["config"]
    assert set(v4["unsupported_keys"]) == {"ppg_period_us", "light_period_us", "pressure_motion_gated"}

    # 0.5.0 understands the period knobs too.
    newer = repo.get_effective("u1", dev, app_version_code=5)
    assert "accel_enabled" in newer["config"]
    assert newer["config"]["ppg_period_us"] == 20_000
    assert newer["config"]["light_period_us"] == 1_000_000
    assert newer["unsupported_keys"] == []


def test_config_rollback_creates_new_revision(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)
    repo.put(user_id="u1", device_id=dev, overrides={"sync_interval_min": 30})

    rolled = repo.rollback(user_id="u1", device_id=dev, revision=1)
    assert rolled.desired_revision == 3
    assert rolled.desired_config["sync_interval_min"] == 0
    assert rolled.ack_status == "pending"

    history = repo.history(user_id="u1", device_id=dev)
    assert [h.revision for h in history] == [3, 2, 1]
    assert history[0].source == "rollback"
    assert history[0].changed_keys == ["sync_interval_min"]

    with pytest.raises(WearableNotFoundError):
        repo.rollback(user_id="u1", device_id=dev, revision=99)


def test_list_history_expires_overdue_commands_on_abandoned_device(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableCommandRepo(db)
    cmd = repo.enqueue(
        user_id="u1",
        device_id=dev,
        action="haptic_pattern",
        parameters={"pattern_id": "ack_short"},
        ttl_sec=10,
    )
    db.execute(
        "UPDATE wearable_commands SET expires_at = ? WHERE id = ?",
        ("2021-01-01T00:00:00+00:00", cmd.id),
    )
    db.commit()

    history = repo.list_history(user_id="u1")
    match = next(c for c in history if c.id == cmd.id)
    assert match.status == "expired"
    assert match.acked_at is not None


def test_ack_for_superseded_revision_does_not_clobber_newer_detail(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableConfigRepo(db)
    repo.ensure_seeded(user_id="u1", device_id=dev)
    repo.put(user_id="u1", device_id=dev, overrides={"sync_interval_min": 30})
    repo.ack(
        user_id="u1",
        device_id=dev,
        revision=2,
        ack_status="pending_restart",
        ack_detail={"marker": "rev2"},
    )
    before = repo.get_effective("u1", dev)

    res = repo.ack(
        user_id="u1",
        device_id=dev,
        revision=1,
        ack_status="rejected",
        ack_detail={"marker": "stale_rev1"},
    )
    assert res.ack_status == "pending_restart"
    after = repo.get_effective("u1", dev)
    assert after["ack_detail"] == before["ack_detail"]
    assert after["last_ack_at"] == before["last_ack_at"]


def test_audio_transcript_selection_reclaims_stale_and_heals_done(db):
    dev = _seed_user_device(db, "u1")
    repo = WearableAudioRepo(db)
    clip, _ = repo.add(
        clip_id="clip_transcript_state",
        user_id="u1",
        device_id=dev,
        session_id=None,
        duration_ms=1000,
        sample_rate=16_000,
        byte_size=44,
        sha256="e" * 64,
        rel_path="u1/audio/clip_transcript_state.wav",
    )
    assert clip["transcript_started_at"] is None

    claimed = repo.mark_transcript_processing("clip_transcript_state", "u1")
    assert claimed is not None
    assert claimed["transcript_status"] == "processing"
    assert claimed["transcript_started_at"] is not None
    # A fresh processing claim is neither listed nor reclaimable.
    assert repo.list_pending_transcriptions(user_id="u1") == []
    assert repo.mark_transcript_processing("clip_transcript_state", "u1") is None

    stale_at = (datetime.now(UTC) - timedelta(minutes=20)).isoformat(
        timespec="seconds"
    )
    db.execute(
        "UPDATE wearable_audio_clips SET transcript_started_at = ? "
        "WHERE id = 'clip_transcript_state'",
        (stale_at,),
    )
    db.commit()
    pending = repo.list_pending_transcriptions(user_id="u1")
    assert [c["id"] for c in pending] == ["clip_transcript_state"]
    reclaimed = repo.mark_transcript_processing("clip_transcript_state", "u1")
    assert reclaimed is not None
    assert reclaimed["transcript_started_at"] != stale_at

    # Done-with-text but unlinked rows heal even at the attempts cap, while
    # retries still respect max_attempts.
    done = repo.mark_transcript_done(
        "clip_transcript_state", "u1", transcript_text="recovered words"
    )
    assert done["transcript_attempts"] == 1
    assert done["note_id"] is None
    db.execute(
        "UPDATE wearable_audio_clips SET transcript_attempts = 3 "
        "WHERE id = 'clip_transcript_state'"
    )
    db.commit()
    healing = repo.list_pending_transcriptions(user_id="u1", max_attempts=3)
    assert [c["id"] for c in healing] == ["clip_transcript_state"]
    repo.attach_note_id("u1", "note_heal", clip_id="clip_transcript_state")
    assert repo.list_pending_transcriptions(user_id="u1", max_attempts=3) == []

    exhausted, _ = repo.add(
        clip_id="clip_exhausted",
        user_id="u1",
        device_id=dev,
        session_id=None,
        duration_ms=1000,
        sample_rate=16_000,
        byte_size=44,
        sha256="f" * 64,
        rel_path="u1/audio/clip_exhausted.wav",
    )
    assert exhausted["transcript_status"] == "pending"
    db.execute(
        "UPDATE wearable_audio_clips SET transcript_attempts = 3 "
        "WHERE id = 'clip_exhausted'"
    )
    db.commit()
    assert repo.list_pending_transcriptions(user_id="u1", max_attempts=3) == []

    failed = repo.mark_transcript_failed(
        "clip_exhausted",
        "u1",
        error="open /srv/watch/models/ggml.bin failed: " + "z" * 500,
        max_attempts=3,
    )
    assert failed["transcript_status"] == "failed"
    assert len(failed["transcript_error"]) <= 300
    assert "/srv/watch" not in failed["transcript_error"]


def test_config_pressure_fifo_latency_guardrail():
    from app.modules.wearables.config import (
        ConfigGuardrailError,
        default_config,
        validate_effective_config,
    )

    cfg = default_config()
    cfg["pressure_period_us"] = 100_000
    cfg["pressure_fifo_latency_us"] = 600_000_000  # 6000 events > 3000 cap
    with pytest.raises(ConfigGuardrailError, match="pressure_fifo_latency_us"):
        validate_effective_config(cfg)


