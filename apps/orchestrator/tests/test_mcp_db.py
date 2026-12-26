"""Read-only adapter, settings and query-authorizer tests for the MCP server."""

from __future__ import annotations

import sqlite3

import pytest

from app.db.connection import connect_db, run_migrations
from app.modules.mcp.config import ensure_loopback, load_settings
from app.modules.mcp.db import DatabaseAdapter, QueryError


@pytest.fixture()
def mcp_env(tmp_path, monkeypatch):
    db_path = tmp_path / "data" / "potaeto.db"
    db_path.parent.mkdir(parents=True)
    conn = connect_db(db_path)
    run_migrations(conn)
    conn.execute(
        "INSERT INTO devices (id, user_id, name, token_hash) VALUES ('d1', 'u_local', 'dev', 'secret-hash')"
    )
    conn.execute(
        "INSERT INTO settings (key, value_json) VALUES ('ics_token_hash', '\"secret\"')"
    )
    conn.execute(
        "INSERT INTO journal_settings (user_id, key, value) VALUES ('u_local', 'ics_token_hash', 'fixture-hash')"
    )
    conn.execute(
        "INSERT INTO journal_entries (id, user_id, device_id, session_id, captured_at, state, transcript_text) "
        "VALUES ('j1', 'u_local', 'd1', 's1', '2026-12-24T10:00:00Z', 'server_verified', 'hello journal')"
    )
    conn.commit()
    conn.close()

    telemetry_path = db_path.parent / "telemetry.db"
    tconn = sqlite3.connect(telemetry_path)
    tconn.execute(
        "CREATE TABLE telemetry_1m (bucket_ms INTEGER PRIMARY KEY, n INTEGER, temp_avg REAL)"
    )
    tconn.execute("INSERT INTO telemetry_1m VALUES (1766500000000, 5, 21.5)")
    tconn.commit()
    tconn.close()

    monkeypatch.setenv("POTAETO_DB_PATH", str(db_path))
    return db_path


def test_load_settings_resolves_derived_paths_and_defaults(mcp_env, monkeypatch):
    for key in (
        "POTAETO_TELEMETRY_DB_PATH",
        "POTAETO_HOST_DB_PATH",
        "POTAETO_PAPERS_DB_PATH",
        "POTAETO_MCP_TOKEN",
        "POTAETO_MCP_ALLOWED_ORIGINS",
        "POTAETO_MCP_ROLE",
        "POTAETO_MCP_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    settings = load_settings(transport="stdio")
    assert settings.db_path == mcp_env
    assert settings.telemetry_db_path == mcp_env.parent / "telemetry.db"
    assert settings.host_db_path == mcp_env.parent / "host.db"
    assert settings.papers_db_path == mcp_env.parent / "papers" / "papers.db"
    assert settings.role == "local"
    assert settings.port == 8020
    assert settings.token == ""
    assert settings.allowed_origins == ()
    assert settings.query_timeout_s == 2.0
    assert settings.max_rows == 200


def test_load_settings_honors_explicit_env(mcp_env, monkeypatch):
    monkeypatch.setenv("POTAETO_MCP_ROLE", "red")
    monkeypatch.setenv("POTAETO_MCP_PORT", "8021")
    monkeypatch.setenv("POTAETO_MCP_TOKEN", "tok")
    monkeypatch.setenv("POTAETO_MCP_ALLOWED_ORIGINS", "http://127.0.0.1, http://localhost")
    monkeypatch.setenv("POTAETO_MCP_QUERY_TIMEOUT_S", "0.5")
    monkeypatch.setenv("POTAETO_MCP_MAX_ROWS", "50")
    settings = load_settings(transport="http")
    assert settings.role == "red"
    assert settings.port == 8021
    assert settings.token == "tok"
    assert settings.allowed_origins == ("http://127.0.0.1", "http://localhost")
    assert settings.query_timeout_s == 0.5
    assert settings.max_rows == 50


def test_http_transport_refuses_non_loopback_bind(mcp_env, monkeypatch):
    monkeypatch.setenv("POTAETO_MCP_HOST", "0.0.0.0")
    with pytest.raises(ValueError):
        load_settings(transport="http")
    for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        assert ensure_loopback(host)
    with pytest.raises(ValueError):
        ensure_loopback("192.0.2.10")


def test_adapter_tables_rows_and_availability(mcp_env):
    settings = load_settings(transport="stdio")
    adapter = DatabaseAdapter(settings)
    try:
        assert adapter.available("potaeto")
        assert adapter.available("telemetry")
        assert not adapter.available("host")
        assert not adapter.available("papers")
        assert "journal_entries" in adapter.tables("potaeto")
        rows = adapter.rows(
            "potaeto",
            "SELECT id, transcript_text FROM journal_entries WHERE id = ?",
            ("j1",),
        )
        assert rows == [{"id": "j1", "transcript_text": "hello journal"}]
        with pytest.raises(KeyError):
            adapter.path("nope")
    finally:
        adapter.close_all()


def test_adapter_open_is_read_only(mcp_env):
    settings = load_settings(transport="stdio")
    adapter = DatabaseAdapter(settings)
    try:
        with adapter.open("potaeto") as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO journal_settings (user_id, key, value) VALUES ('u','k','v')")
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("UPDATE journal_entries SET transcript_text = 'x'")
    finally:
        adapter.close_all()


def test_query_allows_select_and_caps_rows_cells_and_limits(mcp_env):
    settings = load_settings(transport="stdio")
    adapter = DatabaseAdapter(settings)
    try:
        result = adapter.run_query(
            "potaeto",
            "SELECT id, transcript_text FROM journal_entries",
            limit=10,
        )
        assert result["columns"] == ["id", "transcript_text"]
        assert result["rows"] == [{"id": "j1", "transcript_text": "hello journal"}]
        assert result["row_count"] == 1
        assert result["truncated"] is False

        big = adapter.run_query(
            "potaeto",
            "SELECT printf_placeholder AS v FROM (SELECT 'x' AS printf_placeholder) ",
            limit=1,
        )
        assert big["row_count"] == 1

        # Duplicate rows are truncated at the requested cap.
        many = adapter.run_query(
            "potaeto",
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < 5) "
            "SELECT x, 'abcdefghijklmnopqrstuvwxyz' AS s FROM c",
            limit=3,
            max_cell_chars=8,
        )
        assert many["row_count"] == 3
        assert many["truncated"] is True
        assert len(many["rows"][0]["s"]) <= 8

        telemetry = adapter.run_query("telemetry", "SELECT temp_avg FROM telemetry_1m")
        assert telemetry["rows"] == [{"temp_avg": 21.5}]
    finally:
        adapter.close_all()


def test_query_blob_values_are_rendered_safely(mcp_env):
    settings = load_settings(transport="stdio")
    adapter = DatabaseAdapter(settings)
    try:
        result = adapter.run_query("potaeto", "SELECT X'00FF' AS b")
        assert result["rows"] == [{"b": "<blob:2 bytes>"}]
    finally:
        adapter.close_all()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO journal_settings (user_id, key, value) VALUES ('u','k','v')",
        "UPDATE journal_entries SET transcript_text = 'x'",
        "DELETE FROM journal_entries",
        "CREATE TABLE evil (x)",
        "DROP TABLE journal_entries",
        "PRAGMA table_info(journal_entries)",
        "ATTACH DATABASE ':memory:' AS evil",
        "VACUUM",
        "SELECT load_extension('evil')",
        "SELECT randomblob(100)",
        "SELECT zeroblob(100)",
        "SELECT printf('%1000000000s', 'x')",
        "SELECT * FROM devices",
        "SELECT * FROM users",
        "SELECT * FROM settings",
        "SELECT * FROM pairing_codes",
        "SELECT * FROM client_operations",
        "SELECT * FROM sync_changes",
        "SELECT * FROM pragma_table_info('users')",
        "SELECT * FROM pragma_database_list",
        "SELECT * FROM journal_settings",
        "SELECT sql FROM sqlite_master WHERE name = 'users'",
        "SELECT * FROM sqlite_sequence",
        "SELECT * FROM dbstat",
    ],
)
def test_query_denies_writes_pragmas_attach_functions_and_sensitive_tables(mcp_env, sql):
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        with pytest.raises(QueryError):
            adapter.run_query("potaeto", sql)
    finally:
        adapter.close_all()


def test_query_blocks_resource_exhaustion_via_sqlite_limits(mcp_env):
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        with pytest.raises(QueryError):
            adapter.run_query(
                "potaeto",
                "WITH RECURSIVE c(x) AS (VALUES('a') UNION ALL SELECT x||x FROM c LIMIT 28) "
                "SELECT length(x) AS n FROM c",
                timeout_s=0.01,
            )
    finally:
        adapter.close_all()


def test_query_blocks_multi_statement_and_empty_and_non_select(mcp_env):
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        with pytest.raises(QueryError):
            adapter.run_query("potaeto", "")
        with pytest.raises(QueryError):
            adapter.run_query("potaeto", "SELECT 1; SELECT 2")
        with pytest.raises(QueryError):
            adapter.run_query("potaeto", "SELECT 1; DROP TABLE journal_entries")
        with pytest.raises(QueryError):
            adapter.run_query("potaeto", "SELECT * FROM no_such_table")
    finally:
        adapter.close_all()


def test_query_rejects_unknown_or_missing_database(mcp_env):
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        with pytest.raises(QueryError):
            adapter.run_query("nope", "SELECT 1")
        with pytest.raises(QueryError):
            adapter.run_query("host", "SELECT 1")
        with pytest.raises(QueryError):
            adapter.run_query("papers", "SELECT 1")
    finally:
        adapter.close_all()


def test_query_timeout_interrupts_runaway_recursive_query(mcp_env):
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        with pytest.raises(QueryError) as exc:
            adapter.run_query(
                "potaeto",
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
                "SELECT count(*) FROM c",
                timeout_s=0.05,
            )
        assert "interrupt" in str(exc.value).lower() or "timeout" in str(exc.value).lower()
    finally:
        adapter.close_all()


def test_adapter_handles_concurrent_readers_safely(mcp_env):
    from concurrent.futures import ThreadPoolExecutor

    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        def work(i: int) -> dict:
            if i % 2:
                return adapter.rows(
                    "potaeto", "SELECT id FROM journal_entries WHERE id = 'j1'"
                )[0]
            return adapter.run_query(
                "potaeto", "SELECT id FROM journal_entries WHERE id = 'j1'"
            )["rows"][0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(work, range(24)))
        assert results == [{"id": "j1"}] * 24
    finally:
        adapter.close_all()


def test_query_can_read_papers_database_when_present(mcp_env):
    papers_dir = mcp_env.parent / "papers"
    papers_dir.mkdir()
    pconn = sqlite3.connect(papers_dir / "papers.db")
    pconn.execute("CREATE TABLE paper_explainers (explainer_id TEXT PRIMARY KEY, paper_id TEXT)")
    pconn.execute("INSERT INTO paper_explainers VALUES ('ex1', 'p1')")
    pconn.commit()
    pconn.close()
    adapter = DatabaseAdapter(load_settings(transport="stdio"))
    try:
        result = adapter.run_query("papers", "SELECT explainer_id FROM paper_explainers")
        assert result["rows"] == [{"explainer_id": "ex1"}]
        with pytest.raises(QueryError):
            adapter.run_query("papers", "SELECT * FROM devices")  # never allowed anywhere
    finally:
        adapter.close_all()


def test_load_settings_rejects_invalid_port_role_and_timezone_fallback(mcp_env, monkeypatch):
    monkeypatch.setenv("POTAETO_MCP_PORT", "not-a-port")
    with pytest.raises(ValueError):
        load_settings(transport="stdio")
    monkeypatch.setenv("POTAETO_MCP_PORT", "8020")
    monkeypatch.setenv("POTAETO_MCP_ROLE", "../evil")
    with pytest.raises(ValueError):
        load_settings(transport="stdio")
    monkeypatch.setenv("POTAETO_MCP_ROLE", "blue")
    monkeypatch.setenv("POTAETO_USER_TZ", "Not/AZone")
    settings = load_settings(transport="stdio")
    assert settings.user_tz
