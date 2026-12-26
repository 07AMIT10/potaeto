"""Developer CLI: pairing-code creation without a public endpoint."""

import json

from app.auth.pairing import PairingService
from app.cli import create_pairing_code, main
from app.db.connection import connect_db


def test_create_pairing_code_is_exchangeable(tmp_path):
    db_path = tmp_path / "cli.db"
    code = create_pairing_code(db_path=db_path, user_id="u_local")

    conn = connect_db(db_path)
    try:
        result = PairingService(conn).exchange(code, "cli-test-device")
    finally:
        conn.close()

    assert result.user_id == "u_local"
    assert result.device_id


def test_cli_pair_json_uses_env_db_path(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "cli.db"
    monkeypatch.setenv("POTAETO_DB_PATH", str(db_path))

    assert main(["pair", "--user", "u_local", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["user_id"] == "u_local"
    assert payload["ttl_sec"] > 0
    assert payload["code"]

    conn = connect_db(db_path)
    try:
        result = PairingService(conn).exchange(payload["code"], "cli-test-device")
    finally:
        conn.close()
    assert result.user_id == "u_local"


def test_cli_rejects_non_positive_ttl(capsys):
    assert main(["pair", "--ttl", "0"]) == 2
    assert "must be positive" in capsys.readouterr().err


def test_cli_index_memory_indexes_the_markdown_tree(tmp_path, capsys):
    from app.modules.memory.service import MemoryService

    root = tmp_path / "agent-memory"
    node = root / "projects" / "potaeto" / "a.md"
    node.parent.mkdir(parents=True)
    node.write_text(
        "---\nid: a\ntitle: Alpha\nproject: potaeto\nsource: user\n---\nbody",
        encoding="utf-8",
    )
    db_path = tmp_path / "cli.db"

    assert main(["index-memory", "--root", str(root), "--db", str(db_path)]) == 0
    assert "1 memory node(s) updated" in capsys.readouterr().out

    conn = connect_db(db_path)
    try:
        assert MemoryService(conn).recall("a").content.endswith("body")
    finally:
        conn.close()


def _paired_db(tmp_path):
    from app.auth.pairing import PairingService
    from app.db.connection import connect_db, run_migrations
    from app.db.repositories.users import UserRepo

    db_path = tmp_path / "devices.db"
    conn = connect_db(db_path)
    run_migrations(conn)
    UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    paired = svc.exchange(svc.create_code("u1"), "phone")
    conn.close()
    return db_path, paired


def test_cli_devices_lists_devices_without_token_hashes(tmp_path, capsys):
    db_path, paired = _paired_db(tmp_path)
    assert main(["devices", "--db", str(db_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert any(row["id"] == paired.device_id for row in payload)
    assert all("token_hash" not in row for row in payload)


def test_cli_revoke_device_marks_revoked_at(tmp_path, capsys):
    from app.db.connection import connect_db
    from app.db.repositories.devices import DeviceRepo

    db_path, paired = _paired_db(tmp_path)
    assert main(["revoke-device", paired.device_id, "--db", str(db_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"device_id": paired.device_id, "revoked": True}

    conn = connect_db(db_path)
    try:
        assert DeviceRepo(conn).get(paired.device_id).revoked_at is not None
    finally:
        conn.close()


def test_cli_revoke_device_unknown_returns_1(tmp_path, capsys):
    db_path, _ = _paired_db(tmp_path)
    assert main(["revoke-device", "d_missing", "--db", str(db_path)]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_devices_human_output_omits_token_hash(tmp_path, capsys):
    db_path, _ = _paired_db(tmp_path)
    assert main(["devices", "--db", str(db_path)]) == 0
    out = capsys.readouterr().out
    assert "token_hash" not in out
    assert "phone" in out
