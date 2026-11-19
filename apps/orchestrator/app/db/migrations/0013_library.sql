-- 0013_library.sql
-- Audiobook library: works, recordings, chapters, assets, provenance,
-- durable imports, per-user progress/bookmarks, and the playback command queue.
--
-- Conventions match the rest of the schema: TEXT ULID ids, UTC text
-- timestamps, rev/deleted tombstones where users can edit rows, JSON in
-- *_json columns. Additive only: no existing table is altered.

CREATE TABLE IF NOT EXISTS works (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL DEFAULT 'u_local',
    title          TEXT NOT NULL,
    sort_title     TEXT,
    author         TEXT,
    narrator       TEXT,
    language       TEXT NOT NULL DEFAULT 'en',
    description    TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL CHECK (source IN ('librivox', 'personal', 'mixed')),
    year           INTEGER,
    total_seconds  REAL NOT NULL DEFAULT 0,
    chapter_count  INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'ready'
                   CHECK (status IN ('ready', 'importing', 'unavailable')),
    metadata_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    rev            INTEGER NOT NULL DEFAULT 1,
    deleted        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_works_user_recent
    ON works(user_id, deleted, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_works_source
    ON works(source);

CREATE TABLE IF NOT EXISTS recordings (
    id             TEXT PRIMARY KEY,
    work_id        TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    source         TEXT NOT NULL CHECK (source IN ('librivox', 'personal')),
    title          TEXT NOT NULL DEFAULT '',
    narrator       TEXT,
    language       TEXT NOT NULL DEFAULT 'en',
    seq            INTEGER NOT NULL DEFAULT 0,
    total_seconds  REAL NOT NULL DEFAULT 0,
    chapter_count  INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'ready'
                   CHECK (status IN ('ready', 'importing', 'unavailable')),
    metadata_json  TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    deleted        INTEGER NOT NULL DEFAULT 0,
    UNIQUE (work_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_recordings_work
    ON recordings(work_id, deleted);

CREATE TABLE IF NOT EXISTS chapters (
    id                TEXT PRIMARY KEY,
    recording_id      TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    chapter_no        INTEGER NOT NULL,
    title             TEXT NOT NULL,
    start_seconds     REAL NOT NULL DEFAULT 0,
    end_seconds       REAL,
    duration_seconds  REAL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (recording_id, chapter_no)
);

CREATE INDEX IF NOT EXISTS idx_chapters_recording
    ON chapters(recording_id, chapter_no);

CREATE TABLE IF NOT EXISTS assets (
    id                TEXT PRIMARY KEY,
    recording_id      TEXT NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
    chapter_id        TEXT REFERENCES chapters(id) ON DELETE SET NULL,
    variant           TEXT NOT NULL DEFAULT 'original',
    seq               INTEGER NOT NULL DEFAULT 0,
    source_kind       TEXT NOT NULL CHECK (source_kind IN ('local', 'remote')),
    source_ref        TEXT NOT NULL,
    mime_type         TEXT NOT NULL DEFAULT 'application/octet-stream',
    bytes             INTEGER NOT NULL DEFAULT 0,
    duration_seconds  REAL NOT NULL DEFAULT 0,
    sha256            TEXT,
    status            TEXT NOT NULL DEFAULT 'ready'
                      CHECK (status IN ('pending', 'ready', 'missing', 'unavailable')),
    probed_at         TEXT,
    last_verified_at  TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source_kind, source_ref)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_chapter_variant
    ON assets(chapter_id, variant) WHERE chapter_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_assets_recording
    ON assets(recording_id, seq);
CREATE INDEX IF NOT EXISTS idx_assets_status
    ON assets(status);

CREATE TABLE IF NOT EXISTS book_sources (
    id            TEXT PRIMARY KEY,
    work_id       TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    recording_id  TEXT REFERENCES recordings(id) ON DELETE CASCADE,
    source        TEXT NOT NULL,
    remote_id     TEXT NOT NULL,
    remote_url    TEXT,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    fetched_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, remote_id)
);

CREATE INDEX IF NOT EXISTS idx_book_sources_work
    ON book_sources(work_id);

CREATE TABLE IF NOT EXISTS imports (
    id               TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL DEFAULT 'u_local',
    kind             TEXT NOT NULL CHECK (kind IN ('librivox', 'scan', 'upload')),
    status           TEXT NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    stage            TEXT NOT NULL DEFAULT 'queued',
    progress         REAL NOT NULL DEFAULT 0,
    remote_id        TEXT,
    work_id          TEXT REFERENCES works(id) ON DELETE SET NULL,
    params_json      TEXT NOT NULL DEFAULT '{}',
    counts_json      TEXT NOT NULL DEFAULT '{}',
    error            TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT NOT NULL DEFAULT (datetime('now')),
    lease_owner      TEXT,
    lease_until      TEXT,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_imports_pending
    ON imports(status, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_imports_kind
    ON imports(kind, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_imports_active_remote
    ON imports(kind, remote_id)
    WHERE remote_id IS NOT NULL AND status IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS import_events (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id     TEXT NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL,
    payload_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_import_events_import
    ON import_events(import_id, seq);

CREATE TABLE IF NOT EXISTS listening_progress (
    id                 TEXT PRIMARY KEY,
    user_id            TEXT NOT NULL DEFAULT 'u_local',
    work_id            TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    chapter_id         TEXT REFERENCES chapters(id) ON DELETE SET NULL,
    asset_id           TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    position_seconds   REAL NOT NULL DEFAULT 0,
    duration_seconds   REAL NOT NULL DEFAULT 0,
    finished           INTEGER NOT NULL DEFAULT 0,
    device_id          TEXT,
    client_updated_at  TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at         TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_progress_user_recent
    ON listening_progress(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_progress_user_work
    ON listening_progress(user_id, work_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS bookmarks (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL DEFAULT 'u_local',
    work_id           TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    chapter_id        TEXT REFERENCES chapters(id) ON DELETE SET NULL,
    asset_id          TEXT REFERENCES assets(id) ON DELETE SET NULL,
    position_seconds  REAL NOT NULL DEFAULT 0,
    label             TEXT,
    note              TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    deleted           INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_user_work
    ON bookmarks(user_id, work_id, position_seconds)
    WHERE deleted = 0;

CREATE TABLE IF NOT EXISTS playback_state (
    user_id           TEXT PRIMARY KEY,
    work_id           TEXT REFERENCES works(id) ON DELETE SET NULL,
    chapter_id        TEXT REFERENCES chapters(id) ON DELETE SET NULL,
    asset_id          TEXT REFERENCES assets(id) ON DELETE SET NULL,
    position_seconds  REAL NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'idle'
                      CHECK (status IN ('idle', 'playing', 'paused')),
    volume            REAL NOT NULL DEFAULT 1.0,
    rate              REAL NOT NULL DEFAULT 1.0,
    device_id         TEXT,
    heartbeat_at      TEXT,
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS playback_commands (
    id                TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL DEFAULT 'u_local',
    action            TEXT NOT NULL
                      CHECK (action IN ('play', 'pause', 'resume', 'seek',
                                        'next_chapter', 'prev_chapter', 'set_speed')),
    work_id           TEXT REFERENCES works(id) ON DELETE CASCADE,
    chapter_id        TEXT REFERENCES chapters(id) ON DELETE CASCADE,
    asset_id          TEXT REFERENCES assets(id) ON DELETE CASCADE,
    position_seconds  REAL,
    chapter_delta     INTEGER,
    rate              REAL,
    target_device_id  TEXT,
    issued_by         TEXT NOT NULL DEFAULT 'agent',
    status            TEXT NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'applied', 'failed',
                                        'expired', 'unsupported')),
    result_json       TEXT NOT NULL DEFAULT '{}',
    expires_at        TEXT NOT NULL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_playback_commands_pending
    ON playback_commands(user_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_playback_commands_expiry
    ON playback_commands(expires_at);

CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(
    title,
    author,
    narrator,
    description,
    content='works',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS works_fts_ai AFTER INSERT ON works BEGIN
    INSERT INTO works_fts(rowid, title, author, narrator, description)
    VALUES (new.rowid, new.title, new.author, new.narrator, new.description);
END;

CREATE TRIGGER IF NOT EXISTS works_fts_ad AFTER DELETE ON works BEGIN
    INSERT INTO works_fts(works_fts, rowid, title, author, narrator, description)
    VALUES ('delete', old.rowid, old.title, old.author, old.narrator, old.description);
END;

CREATE TRIGGER IF NOT EXISTS works_fts_au AFTER UPDATE OF
    title, author, narrator, description ON works BEGIN
    INSERT INTO works_fts(works_fts, rowid, title, author, narrator, description)
    VALUES ('delete', old.rowid, old.title, old.author, old.narrator, old.description);
    INSERT INTO works_fts(rowid, title, author, narrator, description)
    VALUES (new.rowid, new.title, new.author, new.narrator, new.description);
END;

INSERT INTO works_fts(works_fts) VALUES ('rebuild');
