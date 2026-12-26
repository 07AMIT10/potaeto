-- 0033_papers.sql
-- Research paper registry (thin pointer table).
--
-- Heavy chunks, vectors, graph edges, mastery state, calibration snapshots,
-- telemetry and compiled explainer metadata live in the separate
-- data/papers/papers.db sidecar. This table only indexes papers per user so
-- potaeto.db stays small and chat writes are never blocked by paper ingest.
-- Additive only; TEXT ULID ids, UTC timestamps, no FK on user_id (journal
-- precedent).

CREATE TABLE IF NOT EXISTS papers (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    title          TEXT NOT NULL DEFAULT '',
    authors_json   TEXT NOT NULL DEFAULT '[]',
    source_kind    TEXT NOT NULL DEFAULT 'arxiv'
                   CHECK (source_kind IN ('arxiv', 'pdf', 'doi', 'pmc', 'url')),
    source_ref     TEXT NOT NULL DEFAULT '',
    source_url     TEXT NOT NULL DEFAULT '',
    pdf_sha256     TEXT,
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN (
                       'queued', 'acquiring', 'parsing', 'analyzing',
                       'needs_calibration', 'compiling', 'ready', 'failed'
                   )),
    stage          TEXT NOT NULL DEFAULT 'queued',
    progress       REAL NOT NULL DEFAULT 0.0,
    message        TEXT NOT NULL DEFAULT '',
    error          TEXT,
    ir_relpath     TEXT,
    explainer_id   TEXT,
    meta_json      TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_papers_user_created
    ON papers(user_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_papers_user_status
    ON papers(user_id, status);
CREATE INDEX IF NOT EXISTS idx_papers_user_sha
    ON papers(user_id, pdf_sha256);
