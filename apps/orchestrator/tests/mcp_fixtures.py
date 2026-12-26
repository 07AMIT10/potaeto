"""Shared synthetic Potaeto fixture for MCP tests.

All ids/text are synthetic and neutral. The primary DB is built through the
real migrations so tests exercise the production schema.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from app.db.connection import connect_db, run_migrations


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def seed_workspace(tmp_path: Path) -> dict[str, Path]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "potaeto.db"

    conn = connect_db(db_path)
    run_migrations(conn)

    # --- journal ---------------------------------------------------------
    alpha_summary = {
        "facts": ["Building the Atlas module", "Walked in the park"],
        "people": ["Alex"],
        "open_loops": ["Finish the Atlas module"],
        "verbatim_quote": "the Atlas module matters",
        "mood_language": "curious and motivated",
        "crisis_flag": False,
    }
    old_summary = {
        "facts": ["Baked sourdough bread"],
        "people": [],
        "open_loops": [],
        "verbatim_quote": "flour water salt",
        "mood_language": "calm",
        "crisis_flag": False,
    }
    conn.executemany(
        """
        INSERT INTO journal_entries (
            id, user_id, device_id, session_id, captured_at, state,
            duration_sec, modality, prompt_text, mood_1_5, energy_1_10,
            segment_count, transcript_text, transcript_status, transcript_model,
            summary_json, summary_status
        ) VALUES (?, 'u_local', 'd_journal', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "j_alpha", "sess-alpha", "2026-12-20T10:00:00.000Z", "server_verified",
                120.0, "audio_only", "What stood out today?", 4, 7, 2,
                "I told Potaeto about building the Atlas module and mapping movement data.",
                "done", "whisper-test", json.dumps(alpha_summary), "done",
            ),
            (
                "j_old", "sess-old", "2026-12-10T09:00:00.000Z", "server_verified",
                45.0, "video", "What happened today?", None, None, 1,
                "An older note about sourdough baking and flour water salt.",
                "done", "whisper-test", json.dumps(old_summary), "done",
            ),
            (
                "j_deleted", "sess-del", "2026-12-19T09:00:00.000Z", "deleted",
                30.0, "video", "Deleted", None, None, 1,
                "Deleted Atlas module secret journal entry.",
                "done", "whisper-test", "{}", "pending",
            ),
        ],
    )
    conn.execute(
        "UPDATE journal_entries SET deleted_at = '2026-12-19T10:00:00Z' WHERE id = 'j_deleted'"
    )
    conn.executemany(
        "INSERT INTO journal_fts (entry_id, user_id, summary, transcript) VALUES (?, 'u_local', ?, ?)",
        [
            (
                "j_alpha",
                (
                    "Building the Atlas module Walked in the park Alex Finish the Atlas module "
                    "the Atlas module matters curious and motivated"
                ),
                "I told Potaeto about building the Atlas module and mapping movement data.",
            ),
            (
                "j_old",
                "Baked sourdough bread flour water salt calm",
                "An older note about sourdough baking and flour water salt.",
            ),
        ],
    )
    conn.executemany(
        """
        INSERT INTO journal_segments (
            id, entry_id, user_id, seq, segment_id, sha256, nbytes, ext, path
        ) VALUES (?, 'j_alpha', 'u_local', ?, ?, ?, ?, 'webm', ?)
        """,
        [
            ("seg_a0", 0, "d_journal:sess-alpha:0", "a" * 64, 1024, "videos/2026/12/j_alpha/seg-000.webm"),
            ("seg_a1", 1, "d_journal:sess-alpha:1", "b" * 64, 512, "videos/2026/12/j_alpha/seg-001.webm"),
        ],
    )
    conn.execute(
        "INSERT INTO journal_live_bubbles (id, entry_id, user_id, category, text) "
        "VALUES ('bubble_1', 'j_alpha', 'u_local', 'insight', 'Atlas module idea noted')"
    )

    # --- chats -----------------------------------------------------------
    conn.executemany(
        "INSERT INTO conversations (id, user_id, entity_id, title, created_at, updated_at) "
        "VALUES (?, 'u_local', ?, ?, ?, ?)",
        [
            ("c_chat1", "e_chat1", "Evening chat", "2026-12-21T18:00:00", "2026-12-21T18:10:00"),
            ("c_chat2", "e_chat2", "Old chat", "2026-11-13T18:00:00", "2026-11-13T19:00:00"),
        ],
    )
    messages = [
        ("m_1", 1, "c_chat1", "user", "Earlier message about dinner and tea.", "2026-12-21T18:00:00"),
        ("m_2", 2, "c_chat1", "user", "I told you about the Atlas module idea today.", "2026-12-21T18:01:00"),
        ("m_3", 3, "c_chat1", "assistant", "The Atlas module sounds useful.", "2026-12-21T18:02:00"),
        ("m_4", 4, "c_chat1", "user", "Let's also check movement mapping and the park walk.", "2026-12-21T18:03:00"),
        ("m_5", 5, "c_chat1", "assistant", "Movement mapping is underway.", "2026-12-21T18:04:00"),
        ("m_6", 6, "c_chat1", "user", "Unrelated talk about sourdough starter.", "2026-12-21T18:05:00"),
        ("m_deleted", 7, "c_chat1", "user", "Deleted Atlas module chat line.", "2026-12-21T18:06:00"),
        ("m_old", 1, "c_chat2", "user", "An old chat about books.", "2026-11-13T18:00:00"),
    ]
    for mid, seq, conv, role, content, created in messages:
        conn.execute(
            "INSERT INTO messages (id, seq, conversation_id, user_id, role, content, created_at) "
            "VALUES (?, ?, ?, 'u_local', ?, ?, ?)",
            (mid, seq, conv, role, content, created),
        )
    conn.execute("UPDATE messages SET deleted = 1 WHERE id = 'm_deleted'")

    # --- notes -----------------------------------------------------------
    conn.executemany(
        """
        INSERT INTO notes (
            id, user_id, title, quote, body, source, status, anchor_type, anchor_id,
            tags_json, captured_at, created_at, updated_at
        ) VALUES (?, 'u_local', ?, ?, ?, ?, ?, 'none', NULL, ?, ?, ?, ?)
        """,
        [
            (
                "note_atlas", "Atlas module idea", "build a modular Atlas module",
                "Run modules on local servers.", "voice", "confirmed",
                json.dumps(["idea", "atlas"]), "2026-12-20T11:00:00+00:00",
                "2026-12-20T11:00:00+00:00", "2026-12-20T11:00:00+00:00",
            ),
            (
                "note_bread", "Sourdough recipe", "flour water salt",
                "Bake at high heat.", "manual", "draft",
                json.dumps(["cooking"]), "2026-12-10T11:00:00+00:00",
                "2026-12-10T11:00:00+00:00", "2026-12-10T11:00:00+00:00",
            ),
            (
                "note_deleted", "Deleted note", "Deleted Atlas module note",
                "gone", "manual", "draft",
                "[]", "2026-12-19T11:00:00+00:00",
                "2026-12-19T11:00:00+00:00", "2026-12-19T11:00:00+00:00",
            ),
        ],
    )
    conn.execute(
        "UPDATE notes SET deleted_at = '2026-12-19T12:00:00+00:00' WHERE id = 'note_deleted'"
    )

    # --- memories --------------------------------------------------------
    conn.executemany(
        """
        INSERT INTO memories (
            id, user_id, kind, content, source, source_ref, confidence, scope, status, deleted, created_at, updated_at
        ) VALUES (?, 'u_local', ?, ?, ?, ?, ?, 'project:potaeto', ?, ?, ?, ?)
        """,
        [
            (
                "mem_atlas", "decision", "Atlas module plan: build modular local server modules",
                "opencode", "journal/session-atlas", 0.85, "active", 0,
                "2026-12-20 12:00:00", "2026-12-20 12:00:00",
            ),
            (
                "mem_walk", "journal", "Facts: walked in the park and mapped movement",
                "journal", "journal/j_alpha", 0.6, "active", 0,
                "2026-12-20 12:05:00", "2026-12-20 12:05:00",
            ),
            (
                "mem_retracted", "fact", "Retracted Atlas module claim",
                "opencode", None, 0.4, "retracted", 0,
                "2026-12-20 12:10:00", "2026-12-20 12:10:00",
            ),
            (
                "mem_deleted", "fact", "Deleted Atlas module memory",
                "opencode", None, 0.4, "active", 1,
                "2026-12-20 12:15:00", "2026-12-20 12:15:00",
            ),
        ],
    )

    conn.execute(
        "INSERT OR IGNORE INTO memory_edges (from_id, to_id, kind) VALUES ('mem_atlas', 'mem_walk', 'related')"
    )

    # --- movement --------------------------------------------------------
    conn.execute(
        "INSERT INTO movement_places (id, user_id, name, lat_e7, lon_e7, radius_m, kind, created_at, updated_at) "
        "VALUES ('plc_park', 'u_local', 'Sample Park', 100000000, 200000000, 150, 'park', "
        "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    conn.executemany(
        """
        INSERT INTO movement_sessions (
            id, user_id, kind, source, status, started_at, ended_at, duration_s, moving_s,
            distance_m, ascent_m, descent_m, avg_speed_mps, avg_pace_s_km, steps, cadence_spm,
            point_count, confidence, place_id, route_label, note, created_at, updated_at
        ) VALUES (?, 'u_local', ?, 'auto', ?, ?, ?, ?, ?, ?, 12.0, 8.0, 1.4, 714.0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                "act_walk1", "walk", "recorded", "2026-12-22T07:00:00+00:00",
                "2026-12-22T08:00:00+00:00", 3600, 3000, 5000.0, 6000, 100.0,
                3, 0.9, "plc_park", "Morning loop", "Felt great walking through the park",
                "2026-12-22T08:01:00+00:00", "2026-12-22T08:01:00+00:00",
            ),
            (
                "act_dismissed", "run", "dismissed", "2026-12-18T07:00:00+00:00",
                "2026-12-18T07:30:00+00:00", 1800, 1700, 3000.0, None, None,
                1, 0.4, None, "Dismissed Atlas run", "dismissed walk",
                "2026-12-18T08:00:00+00:00", "2026-12-18T08:00:00+00:00",
            ),
        ],
    )
    # Fix nullable columns on dismissed row via explicit NULL widths.
    conn.execute(
        "UPDATE movement_sessions SET ascent_m = 0, descent_m = 0, avg_speed_mps = 1.7, "
        "avg_pace_s_km = 588.0, steps = NULL, cadence_spm = NULL, confidence = 0.4 WHERE id = 'act_dismissed'"
    )
    conn.executemany(
        "INSERT INTO movement_samples (session_id, seq, t_ms, lat_e7, lon_e7, ele_m, accuracy_m, speed_mps, hr) "
        "VALUES ('act_walk1', ?, ?, ?, ?, ?, 5.0, 1.4, 110)",
        [
            (0, 1797900000000, 100000000, 200000000, 920.0),
            (1, 1797901800000, 129610000, 776460000, 925.0),
            (2, 1797903600000, 129620000, 776470000, 930.0),
        ],
    )
    conn.executemany(
        "INSERT INTO movement_events (session_id, seq, t_ms, kind, payload_json) "
        "VALUES ('act_walk1', ?, ?, ?, '{}')",
        [(0, 1797900000000, "start"), (1, 1797903600000, "stop")],
    )
    conn.execute(
        "INSERT INTO movement_laps (session_id, idx, start_ms, end_ms, distance_m, duration_s, ascent_m) "
        "VALUES ('act_walk1', 0, 1797900000000, 1797903600000, 5000.0, 3600, 12.0)"
    )

    # --- wearables -------------------------------------------------------
    conn.execute(
        "INSERT OR IGNORE INTO devices (id, user_id, name, token_hash) "
        "VALUES ('d_watch', 'u_local', 'watch', 'fixture-hash')"
    )
    conn.execute(
        "INSERT INTO wearable_sessions (id, user_id, device_id, status, started_at, ended_at, "
        "anchor_utc_ms, anchor_elapsed_ns, created_at, updated_at) "
        "VALUES ('ws_1', 'u_local', 'd_watch', 'completed', '2026-12-22T00:00:00+00:00', "
        "'2026-12-22T08:00:00+00:00', 1797897600000, 0, '2026-12-22T00:00:00+00:00', "
        "'2026-12-22T08:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO notes (id, user_id, title, quote, body, source, status, tags_json, "
        "captured_at, created_at, updated_at) VALUES ('note_voice', 'u_local', "
        "'Watch Voice Note 2026-12-22', 'Atlas module morning walk', "
        "'Watch voice note transcript summary.', 'voice', 'draft', '[]', "
        "'2026-12-22T02:00:00+00:00', '2026-12-22T02:00:00+00:00', '2026-12-22T02:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO wearable_audio_clips (id, user_id, device_id, session_id, duration_ms, "
        "sample_rate, byte_size, sha256, rel_path, created_at, chain_id, part_index, is_final, "
        "captured_utc_ms, clock_source, transcript_text, transcript_status, note_id) "
        "VALUES ('wclip_1', 'u_local', 'd_watch', 'ws_1', 60000, 16000, 1000, 'clip-sha', "
        "'ws_1/audio/wclip_1.wav', '2026-12-22T02:00:00+00:00', 'wchain_1', 0, 1, "
        "?, 'system', 'Watch voice note about the Atlas module and morning walk.', 'done', 'note_voice')",
        (_ms("2026-12-22T02:00:00Z"),),
    )
    conn.execute(
        "INSERT INTO wearable_audio_clips (id, user_id, device_id, session_id, duration_ms, "
        "sample_rate, byte_size, sha256, rel_path, created_at, transcript_status) "
        "VALUES ('wclip_pending', 'u_local', 'd_watch', 'ws_1', 30000, 16000, 500, 'clip-sha2', "
        "'ws_1/audio/wclip_pending.wav', '2026-12-22T03:00:00+00:00', 'pending')"
    )
    conn.execute(
        "INSERT INTO wearable_session_analytics (session_id, user_id, computed_at, hr_bpm_est, "
        "hrv_rmssd_ms, hrv_sdnn_ms, ibi_count, ppg_sqi, motion_rms, steps_delta, marker_count, summary_json) "
        "VALUES ('ws_1', 'u_local', '2026-12-22T08:05:00+00:00', 72.5, 60.0, 55.0, 1000, 0.9, "
        "0.5, 500, 2, '{\"worn_min\": 400, \"sleep\": {\"tst_min\": 390}, \"series\": {\"hr\": [1,2,3]}}')"
    )
    conn.execute(
        "INSERT INTO wearable_daily_rollups (user_id, local_date, tz_name, session_count, chunk_count, "
        "steps_delta, active_min, worn_min, hr_mean, sleep_tst_min, sleep_spt_min, sleep_efficiency, "
        "waso_min, awakenings, sleep_validity, resting_hr_bpm, resting_hr_n, quality_tier, "
        "algorithm_version, body_json, pipeline_ver, computed_at) VALUES ('u_local', '2026-12-22', "
        "'UTC+05:30', 1, 5, 6200, 45.0, 400.0, 72.5, 390.0, 420.0, 88.0, 20.0, 3, 'ok', 60.0, 10, "
        "'high', 'body-v5', ?, 'rollup-v1', '2026-12-22T08:05:00+00:00')",
        (
            json.dumps(
                {
                    "sleep_validity": "ok",
                    "resting_hr_bpm": 60.0,
                    "tags": {"voice_note": {"count": 1}},
                    "series": {"hr": [72, 73, 74]},
                }
            ),
        ),
    )

    # --- goals -----------------------------------------------------------
    conn.execute(
        "INSERT INTO goals (id, user_id, title, why, horizon, status, start_date, target_date, created_at, updated_at) "
        "VALUES ('goal_1', 'u_local', 'Build the Atlas module', 'Local modular tools for energy and focus', "
        "'1y', 'active', '2026-12-01', '2027-12-01', '2026-12-01T00:00:00+00:00', '2026-12-20T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO milestones (id, goal_id, user_id, title, due_date, status, created_at, updated_at) "
        "VALUES ('ms_1', 'goal_1', 'u_local', 'Ship modular runtime', '2027-03-01', 'pending', "
        "'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO progress_events (id, goal_id, user_id, milestone_id, occurred_on, delta, note, source, created_at) "
        "VALUES ('pe_1', 'goal_1', 'u_local', 'ms_1', '2026-12-20', 0.5, 'Started the Atlas module runtime', "
        "'manual', '2026-12-20T00:00:00+00:00')"
    )

    # --- library / reading ----------------------------------------------
    conn.execute(
        "INSERT INTO works (id, user_id, title, author, description, source, total_seconds, chapter_count, status) "
        "VALUES ('w_book', 'u_local', 'Atomic Habits', 'Alex Author', 'Habits and systems for focus.', "
        "'personal', 3600, 1, 'ready')"
    )
    conn.execute(
        "INSERT INTO recordings (id, work_id, source, title, total_seconds, chapter_count) "
        "VALUES ('rec_1', 'w_book', 'personal', 'Atomic Habits Recording', 3600, 1)"
    )
    conn.execute(
        "INSERT INTO chapters (id, recording_id, chapter_no, title, start_seconds, duration_seconds) "
        "VALUES ('ch_1', 'rec_1', 1, 'Systems over goals', 0, 1800)"
    )
    conn.execute(
        "INSERT INTO reading_progress (id, user_id, work_id, source, position_kind, position_value, percent, captured_at) "
        "VALUES ('rp_1', 'u_local', 'w_book', 'kindle', 'percent', 42.0, 42.0, '2026-12-21T10:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO bookmarks (id, user_id, work_id, chapter_id, position_seconds, label, note, created_at) "
        "VALUES ('bm_1', 'u_local', 'w_book', 'ch_1', 120, 'Key idea', 'Systems beat goals', '2026-12-21T10:05:00+00:00')"
    )

    # --- papers ----------------------------------------------------------
    paper_meta = {
        "filename": "attention.pdf",
        "metadata": {"abstract": "Transformers use attention for sequence modeling."},
    }
    conn.execute(
        "INSERT INTO papers (id, user_id, title, authors_json, source_kind, source_ref, status, meta_json) "
        "VALUES ('p_paper', 'u_local', 'Attention Is All You Need', '[\"Alex Author\"]', 'arxiv', "
        "'1706.03762', 'ready', ?)",
        (json.dumps(paper_meta),),
    )

    # --- patterns / episodes / jobs -------------------------------------
    conn.execute(
        "INSERT INTO patterns (id, name, scope, kind, status, signature_json, schedule_json, confidence, "
        "occurrence_count, first_seen_ms, last_seen_ms, created_by, notes, dedupe_key, created_at, updated_at) "
        "VALUES ('pat_1', 'Evening desk lamp', 'room', 'light_step', 'named', '{}', '{}', 0.8, 3, "
        "1797900000000, 1798000000000, 'user', 'Lamp turns on around 7 pm near the desk.', 'dedupe-pat-1', "
        "'2026-12-20T00:00:00+00:00', '2026-12-22T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO episodes (id, pattern_id, scope, kind, start_ms, end_ms, score, quality, signals_json, "
        "evidence_json, status, dedupe_key, created_at) VALUES ('ep_1', 'pat_1', 'room', 'light_step', "
        "1797900000000, 1797901800000, 0.9, 0.8, '{\"light\": \"+50\"}', '{\"delta\": 50}', 'detected', "
        "'dedupe-ep-1', '2026-12-20T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO jobs (id, name, schedule, timezone, workflow_json, enabled) VALUES "
        "('job_1', 'Digest', '0 8 * * *', 'UTC', '{}', 1)"
    )

    conn.commit()
    conn.close()

    # --- telemetry / host / papers sidecars ------------------------------
    telemetry_path = data_dir / "telemetry.db"
    tconn = sqlite3.connect(telemetry_path)
    tconn.execute(
        "CREATE TABLE telemetry_1m (bucket_ms INTEGER PRIMARY KEY, n INTEGER, temp_avg REAL, hum_avg REAL)"
    )
    tconn.execute(
        "CREATE TABLE telemetry_1h (bucket_ms INTEGER PRIMARY KEY, n INTEGER, temp_avg REAL)"
    )
    tconn.execute(
        "CREATE TABLE telemetry_1d (bucket_ms INTEGER PRIMARY KEY, n INTEGER, temp_avg REAL)"
    )
    tconn.execute(
        "CREATE TABLE sensor_samples (id INTEGER PRIMARY KEY, ts_ms INTEGER, temp_c REAL)"
    )
    tconn.execute("INSERT INTO telemetry_1m VALUES (1797900000000, 10, 21.5, 40.0)")
    tconn.execute("INSERT INTO telemetry_1h VALUES (1797897600000, 60, 21.5)")
    tconn.execute("INSERT INTO telemetry_1d VALUES (1797897600000, 600, 21.5)")
    tconn.commit()
    tconn.close()

    host_path = data_dir / "host.db"
    hconn = sqlite3.connect(host_path)
    hconn.execute(
        "CREATE TABLE host_samples (ts_ms INTEGER PRIMARY KEY, cpu_temp_c REAL, mem_avail_mb REAL)"
    )
    hconn.execute("CREATE TABLE host_1h (bucket_ms INTEGER PRIMARY KEY, n INTEGER)")
    hconn.execute("CREATE TABLE host_1d (bucket_ms INTEGER PRIMARY KEY, n INTEGER)")
    hconn.execute("INSERT INTO host_samples VALUES (1797900000000, 48.0, 2048.0)")
    hconn.commit()
    hconn.close()

    papers_dir = data_dir / "papers"
    papers_dir.mkdir()
    papers_path = papers_dir / "papers.db"
    pconn = sqlite3.connect(papers_path)
    pconn.execute(
        "CREATE TABLE paper_explainers (explainer_id TEXT PRIMARY KEY, paper_id TEXT, user_id TEXT, "
        "calibration_id TEXT, calibration_json TEXT, html_relpath TEXT, public_html_relpath TEXT, "
        "qa_report_json TEXT, created_at TEXT, updated_at TEXT)"
    )
    pconn.execute(
        "CREATE TABLE nodes (node_id TEXT PRIMARY KEY, user_id TEXT, paper_id TEXT, node_type TEXT, "
        "layer TEXT, title TEXT, content TEXT, json_payload TEXT, visibility TEXT, confidence REAL, created_at TEXT)"
    )
    pconn.execute(
        "INSERT INTO paper_explainers VALUES ('ex_1', 'p_paper', 'u_local', NULL, '{}', "
        "'p_paper/explainers/ex_1.html', '', '{\"status\": \"ok\"}', '2026-12-21T00:00:00Z', '2026-12-21T00:00:00Z')"
    )
    pconn.execute(
        "INSERT INTO nodes VALUES ('node_1', 'u_local', 'p_paper', 'concept', 'structural', "
        "'Self-attention', 'Attention relates tokens in a sequence.', '{}', 'private_user', 0.9, '2026-12-21T00:00:00Z')"
    )
    pconn.commit()
    pconn.close()

    return {
        "data_dir": data_dir,
        "db_path": db_path,
        "telemetry_db_path": telemetry_path,
        "host_db_path": host_path,
        "papers_db_path": papers_path,
    }


def env_for(paths: dict[str, Path], **extra: str) -> dict[str, str]:
    env = {
        "POTAETO_DB_PATH": str(paths["db_path"]),
        "POTAETO_TELEMETRY_DB_PATH": str(paths["telemetry_db_path"]),
        "POTAETO_HOST_DB_PATH": str(paths["host_db_path"]),
        "POTAETO_PAPERS_DB_PATH": str(paths["papers_db_path"]),
        "POTAETO_USER_TZ": "UTC",
    }
    env.update(extra)
    return env
