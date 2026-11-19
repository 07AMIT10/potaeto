# Voice Endpoint Authentication Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Put every voice HTTP and WebSocket route behind the existing 30-day device bearer token, validated by the standalone worker against a read-only view of the shared SQLite database, with a `warn` -> `enforce` rollout that cannot strand an installed APK.

**Architecture:** Add one shared device resolver (`resolve_device`) and two thin credential dependencies, one for `Request` and one for `WebSocket`. The worker gets a per-request read-only SQLite lookup and a `create_voice_app(settings)` factory; the core keeps using its shared connection. HTTP accepts `Authorization: Bearer` then the `potaeto_device` cookie; WebSockets accept the same two and then `Sec-WebSocket-Protocol: potaeto.v1, <token>`, authenticated before `accept()`. Clients move to one helper that always sends `credentials: 'include'`, the bearer header where possible, and the subprotocol for sockets. No query-string tokens exist in either direction.

**Tech Stack:** Python 3.13, FastAPI 0.162 / Starlette 1.10, SQLite (WAL), pytest + `TestClient`, TypeScript, React 19, Next.js 16 static export, Tauri v2 Android WebView, Vitest + Testing Library.

**Spec:** `docs/superpowers/specs/2026-11-19-residual-hardening-design.md` (Track B, §4)
**Research:** `/tmp/opencode/research-voice-auth.md` (implementation evidence; not committed)

## Global Constraints

- Keep the existing 30-day device bearer token. No new token type, secret, key, endpoint, or network hop.
- Credential order: `Authorization: Bearer` -> `potaeto_device` cookie -> WebSocket subprotocol. Never read a token from the query string.
- HTTP routes to protect: `POST /v1/voice/synthesize`, `POST /v1/voice/transcribe`, `POST /v1/voice/stream/tts`.
- WebSocket routes to protect: `/v1/voice/stream/tts`, `/v1/voice/stream/stt`, `/v1/voice/duplex`. Authenticate before `accept()`.
- Worker DB access is read-only and per request: `mode=ro` URI, `PRAGMA query_only=ON`, `PRAGMA busy_timeout=2000`. No positive auth cache. A replaced database file (inode change) must be observed on the next request.
- DB missing, unreadable, or schema-incompatible: `503` with `Retry-After: 5`. Never fall back to allowing the request.
- Modes: `POTAETO_VOICE_AUTH=warn|enforce`. Unset or `warn` allows but logs `auth=missing|invalid|ok`; `enforce` rejects. Any unknown non-empty value is treated as `enforce`.
- Never log a token, the `Authorization` header, a device id, or a query string. Log only `auth=<state> mode=<mode> transport=<http|ws>`.
- `GET /health` stays public on the worker.
- Worker CORS uses `settings.cors_origins` exactly; remove `allow_origin_regex`. Preflight stays unauthenticated.
- `POST /synthesize` returns `Cache-Control: private, max-age=86400`; `POST /stream/tts` returns `Cache-Control: private`. 401 and 503 carry no cache header; `/transcribe` sends `Cache-Control: no-store`.
- Caps: synthesized text `max_length=4000` characters (Pydantic, `422`); transcribe upload `25 * 1024 * 1024` bytes (`413`), read at most `cap + 1` bytes before any model work.
- `potaeto.db`, `potaeto.db-wal`, and `potaeto.db-shm` are group/user-readable only (`0640`, or `0600` if core and voice never share a group).
- CLI: `python -m app.cli devices` and `python -m app.cli revoke-device <device-id>`. Never print `token_hash`.
- Deferred, do not implement here: `UNIQUE INDEX devices(token_hash)`, worker systemd sandboxing, rate limiting, and cutting an already-open WebSocket on revocation.
- No client change may silently fall back to device/WAV speech after a `401`. Surface one re-pair message.

## Review Focus

These are the failure modes the spec implies but no acceptance line names directly. Each gets a test in the owning task.

1. **A database path containing `?`, `#`, or a space.** `mode=ro` is a URI, so a raw `f"file:{path}?mode=ro"` breaks or silently addresses another file. Expect normal token resolution for `/tmp/voice db #1.db`; owner Task 3 (`test_read_only_lookup_handles_path_with_spaces_and_specials`).
2. **A proxy that does not preserve or echo `Sec-WebSocket-Protocol`.** A browser only keeps a socket when the server selects an offered protocol. Expect `101` and `accepted_subprotocol == "potaeto.v1"`; owner Task 5 (`test_ws_stt_accepts_subprotocol_token_and_streams`) plus the Task 8 Caddy probe.
3. **Backup/restore swaps the database inode under the worker.** A long-lived handle would keep accepting a revoked device from the old file. Expect the new file's tokens to apply on the next request; owner Task 3 (`test_replaced_database_is_reopened`).
4. **A malformed `Authorization` header plus a valid cookie.** Expect `401`, not a cookie fallback: a present but non-bearer header is a client error, and falling through hides it. Owner Task 4 (`test_malformed_authorization_does_not_fall_back_to_cookie`).
5. **The second sentence of a reply returns `401` after the first sentence already played.** Expect playback to stop cleanly, one re-pair message, and no WAV/device-TTS fallback overlapping the first sentence. Owner Task 7 (`it('stops without WAV fallback when the second sentence returns 401')`).

## File Map

**Backend create**
- `apps/orchestrator/app/auth/device_lookup.py` — `DeviceIdentity`, shared `resolve_device`, `SharedConnectionLookup`, `ReadOnlyDeviceLookup`, `VoiceAuthUnavailable`.
- `apps/orchestrator/app/auth/voice.py` — credential extraction, subprotocol parsing, mode handling, HTTP/WS dependencies, `accept_voice_websocket`.
- `apps/orchestrator/app/logging_setup.py` — one `configure_logging()` used by core and worker.
- `apps/orchestrator/tests/test_device_lookup.py`
- `apps/orchestrator/tests/test_voice_auth_config.py`
- `apps/orchestrator/tests/test_voice_readonly_db.py`
- `apps/orchestrator/tests/test_voice_auth.py`
- `apps/orchestrator/tests/test_voice_ws_auth.py`

**Backend modify**
- `apps/orchestrator/app/auth/dependencies.py`
- `apps/orchestrator/app/api/voice.py`
- `apps/orchestrator/app/voice/server.py`
- `apps/orchestrator/app/config.py`
- `apps/orchestrator/app/main.py`
- `apps/orchestrator/app/db/repositories/devices.py`
- `apps/orchestrator/app/cli.py`
- `apps/orchestrator/tests/test_cli.py`

**Frontend create**
- `src/lib/voice/auth.ts`
- `src/lib/voice/auth.test.ts`
- `src/lib/voice/transcribe.ts`
- `src/lib/voice/transcribe.test.ts`
- `src/components/chat/VoiceInputButton.test.tsx`

**Frontend modify**
- `src/lib/voice/streaming-speech.ts`, `speech.ts`, `hands-free-controller.ts`, `duplex-client.ts`, `streaming-stt.ts`, `gapless-audio.ts`
- `src/components/chat/VoiceInputButton.tsx`, `VoiceAmbientOrb.tsx`
- `src/app/(app)/chat/[entityId]/ChatUI.tsx`
- `src/lib/voice/streaming-speech.test.ts`, `speech.test.ts`, `hands-free-controller.test.ts`, `duplex-client.test.ts`, `streaming-voice.test.ts`
- `src/components/chat/VoiceAmbientOrb.test.tsx`
- `deploy/README.md`

**Task/coverage map**

| Requested coverage | Task |
|---|---|
| Shared resolver + tests | 1 |
| Config/settings + warn logging | 2 |
| Worker read-only DB + factory + fail closed | 3 |
| HTTP deps + 3 routes + CORS/cache/caps | 4 |
| WS subprotocol + deny before accept | 5 |
| `devices` / `revoke-device` CLI | 6 |
| Client helper + all callers | 7 |
| Deploy/rollout runbook | 8 |
| Full §6.3 matrix + latency + log checks | 9 |

---

### Task 1: Shared device resolver

**Files:**
- Create: `apps/orchestrator/app/auth/device_lookup.py`
- Modify: `apps/orchestrator/app/auth/dependencies.py:60-69`
- Test: `apps/orchestrator/tests/test_device_lookup.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class DeviceIdentity: user_id: str; device_id: str`
  - `def resolve_device(conn: sqlite3.Connection, token: str) -> DeviceIdentity | None`
  - `class SharedConnectionLookup: def __init__(self, conn: sqlite3.Connection) -> None; def resolve(self, token: str) -> DeviceIdentity | None`
  - `class VoiceAuthUnavailable(RuntimeError)`

- [ ] **Step 1: Write the failing test**

```python
# apps/orchestrator/tests/test_device_lookup.py
from __future__ import annotations

import pytest

from app.auth.device_lookup import SharedConnectionLookup, resolve_device
from app.db.connection import connect_db, run_migrations


def _pair(conn, name: str = "phone") -> str:
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


def test_resolve_device_returns_identity_for_active_token(db):
    token = _pair(db)
    identity = resolve_device(db, token)
    assert identity is not None
    assert identity.user_id == "u1"
    assert identity.device_id.startswith("d_")


def test_resolve_device_returns_none_for_unknown_token(db):
    _pair(db)
    assert resolve_device(db, "A" * 43) is None


def test_resolve_device_returns_none_for_revoked_device(db):
    token = _pair(db)
    db.execute("UPDATE devices SET revoked_at = datetime('now')")
    db.commit()
    assert resolve_device(db, token) is None


def test_shared_connection_lookup_matches_resolve_device(db):
    token = _pair(db)
    assert SharedConnectionLookup(db).resolve(token) == resolve_device(db, token)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_device_lookup.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.auth.device_lookup'`.

- [ ] **Step 3: Implement the resolver**

`resolve_device` hashes with `app.auth.tokens.hash_token`, then runs one autocommit query and reads the row by position (works with and without `sqlite3.Row`):

```sql
SELECT id, user_id, revoked_at FROM devices WHERE token_hash = ?
```

Return `None` when the row is missing or `revoked_at` is not `None`. Do not add an index, transaction, cache, or `SELECT *`. `SharedConnectionLookup.resolve` delegates to `resolve_device`.

Modify `require_device` to call `resolve_device(get_db(request), token)` and convert the identity to `AuthContext(user_id=identity.user_id, device_id=identity.device_id)`. Keep the existing missing-token vs invalid-token 401 details in the core. Remove the now-unused `DeviceRepo` and `hash_token` imports from `dependencies.py`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_device_lookup.py tests/test_auth.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/auth/device_lookup.py \
        apps/orchestrator/app/auth/dependencies.py \
        apps/orchestrator/tests/test_device_lookup.py
git commit -m "refactor(auth): share device resolution between core and voice"
```

---

### Task 2: Configuration, logging, and warn mode

**Files:**
- Create: `apps/orchestrator/app/auth/voice.py` (mode helper only in this task)
- Create: `apps/orchestrator/app/logging_setup.py`
- Modify: `apps/orchestrator/app/config.py:50-160`
- Modify: `apps/orchestrator/app/main.py:55-74` (delegate `_configure_logging`)
- Test: `apps/orchestrator/tests/test_voice_auth_config.py`

**Interfaces:**
- Produces:
  - `Settings.voice_auth: str = "warn"`
  - `Settings.voice_max_upload_bytes: int = 26214400`
  - `def auth_mode(settings: object) -> str` returning `"warn"` or `"enforce"`
  - `def configure_logging() -> None`

- [ ] **Step 1: Write the failing tests**

```python
# apps/orchestrator/tests/test_voice_auth_config.py
from __future__ import annotations

import logging

from app.auth.voice import auth_mode
from app.config import Settings, get_settings


def test_settings_default_to_warn():
    assert Settings().voice_auth == "warn"


def test_settings_read_voice_auth_env(monkeypatch):
    monkeypatch.setenv("POTAETO_VOICE_AUTH", "enforce")
    monkeypatch.setenv("POTAETO_VOICE_MAX_UPLOAD_BYTES", "1024")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.voice_auth == "enforce"
        assert settings.voice_max_upload_bytes == 1024
    finally:
        get_settings.cache_clear()


def test_auth_mode_defaults_to_warn_and_accepts_enforce():
    assert auth_mode(Settings()) == "warn"
    assert auth_mode(Settings(voice_auth="enforce")) == "enforce"


def test_unknown_auth_mode_enforces():
    assert auth_mode(Settings(voice_auth="sometimes")) == "enforce"


def test_configure_logging_raises_app_logger_level(caplog):
    from app.logging_setup import configure_logging

    configure_logging()
    with caplog.at_level(logging.INFO, logger="app.auth.voice"):
        logging.getLogger("app.auth.voice").info("voice auth=missing mode=warn transport=http")
    assert "voice auth=missing" in caplog.text
    assert logging.getLogger("app").getEffectiveLevel() <= logging.INFO
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_auth_config.py -v`
Expected: FAIL (`ImportError: app.auth.voice`, then missing Settings fields).

- [ ] **Step 3: Implement settings and logging**

Add the two fields to `Settings` and to `get_settings()`:

```python
voice_auth=_env_str("POTAETO_VOICE_AUTH", default="warn").lower(),
voice_max_upload_bytes=_env_positive_int(
    "POTAETO_VOICE_MAX_UPLOAD_BYTES", 25 * 1024 * 1024
),
```

`auth_mode` returns `"warn"` only when the normalized value is exactly `"warn"`; everything else returns `"enforce"`.

Move the body of `main._configure_logging` into `app/logging_setup.py::configure_logging`, and make `main._configure_logging` call it (or import it as `_configure_logging`) so existing call sites do not change.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_auth_config.py tests/test_api.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/auth/voice.py \
        apps/orchestrator/app/config.py \
        apps/orchestrator/app/logging_setup.py \
        apps/orchestrator/app/main.py \
        apps/orchestrator/tests/test_voice_auth_config.py
git commit -m "feat(voice): add voice auth mode and worker logging"
```

---

### Task 3: Worker read-only database and app factory

**Files:**
- Modify: `apps/orchestrator/app/auth/device_lookup.py`
- Modify: `apps/orchestrator/app/voice/server.py`
- Test: `apps/orchestrator/tests/test_voice_readonly_db.py`

**Interfaces:**
- Consumes: `resolve_device`, `DeviceIdentity`, `VoiceAuthUnavailable` from Task 1; `Settings.voice_auth` from Task 2.
- Produces:
  - `class ReadOnlyDeviceLookup: def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 2000) -> None; def resolve(self, token: str) -> DeviceIdentity | None`
  - `def create_voice_app(settings: Settings | None = None) -> FastAPI`
  - module-level `app = create_voice_app()` and `app.state.voice_device_lookup`

- [ ] **Step 1: Write the failing tests**

```python
# apps/orchestrator/tests/test_voice_readonly_db.py
from __future__ import annotations

import os

import pytest

from app.auth.device_lookup import ReadOnlyDeviceLookup, VoiceAuthUnavailable
from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.voice.server import create_voice_app


def _pair(conn, name: str) -> str:
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


def _seed(path):
    conn = connect_db(path)
    run_migrations(conn)
    token = _pair(conn, "phone")
    conn.close()
    return token


def test_read_only_lookup_resolves_and_rejects_revocation(tmp_path):
    path = tmp_path / "voice.db"
    token = _seed(path)
    lookup = ReadOnlyDeviceLookup(path)
    assert lookup.resolve(token) is not None

    conn = connect_db(path)
    conn.execute("UPDATE devices SET revoked_at = datetime('now')")
    conn.commit()
    conn.close()
    assert lookup.resolve(token) is None


def test_read_only_lookup_raises_when_database_is_missing(tmp_path):
    with pytest.raises(VoiceAuthUnavailable):
        ReadOnlyDeviceLookup(tmp_path / "missing.db").resolve("A" * 43)


def test_read_only_lookup_raises_on_an_unreadable_database(tmp_path):
    path = tmp_path / "not-a-db.sqlite"
    path.write_bytes(b"not a sqlite database")
    with pytest.raises(VoiceAuthUnavailable):
        ReadOnlyDeviceLookup(path).resolve("A" * 43)


def test_read_only_lookup_handles_path_with_spaces_and_specials(tmp_path):
    path = tmp_path / "voice db #1 ?.db"
    token = _seed(path)
    assert ReadOnlyDeviceLookup(path).resolve(token) is not None


def test_replaced_database_is_reopened(tmp_path):
    live = tmp_path / "voice.db"
    old_token = _seed(live)
    replacement = tmp_path / "replacement.db"
    new_token = _seed(replacement)

    os.replace(replacement, live)

    lookup = ReadOnlyDeviceLookup(live)
    assert lookup.resolve(new_token) is not None
    assert lookup.resolve(old_token) is None


def test_create_voice_app_uses_a_read_only_lookup(tmp_path):
    app = create_voice_app(Settings(db_path=str(tmp_path / "voice.db"), voice_auth="enforce"))
    assert isinstance(app.state.voice_device_lookup, ReadOnlyDeviceLookup)
    assert app.state.settings.voice_auth == "enforce"


def test_create_voice_app_rejects_memory_database():
    with pytest.raises(ValueError, match="file-backed"):
        create_voice_app(Settings(db_path=":memory:"))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_readonly_db.py -v`
Expected: FAIL (`ReadOnlyDeviceLookup` and `create_voice_app` do not exist).

- [ ] **Step 3: Implement the read-only lookup and factory**

`ReadOnlyDeviceLookup.resolve` opens a fresh connection per call, so a replaced file is observed by construction:

```python
uri = f"{Path(self.db_path).expanduser().resolve().as_uri()}?mode=ro"
conn = sqlite3.connect(uri, uri=True)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA query_only=ON")
conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
try:
    return resolve_device(conn, token)
finally:
    conn.close()
```

Wrap `sqlite3.Error` and `OSError` as `VoiceAuthUnavailable("device database unavailable")`. Do not catch programming errors. A read-only WAL open can fail when the core is stopped and `-shm` is absent; that must produce 503 (fail closed), never a read-write fallback and never an allow.

`create_voice_app(settings=None)` must keep the current title/version/lifespan, build `app.state.settings`, build `app.state.voice_device_lookup = ReadOnlyDeviceLookup(settings.db_path)`, call `configure_logging()`, keep `app.include_router(voice_router)`, keep `/health`, and replace the CORS `allow_origin_regex` with exact `settings.cors_origins`. Raise `ValueError("the voice worker requires a file-backed POTAETO_DB_PATH")` for `:memory:`. Finish with:

```python
app = create_voice_app()
```

So `uvicorn app.voice.server:app` and existing imports keep working.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_readonly_db.py tests/test_voice.py::test_voice_standalone_server tests/test_voice_cors.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/auth/device_lookup.py \
        apps/orchestrator/app/voice/server.py \
        apps/orchestrator/tests/test_voice_readonly_db.py
git commit -m "feat(voice): validate device tokens with a read-only database"
```

---

### Task 4: HTTP authentication and route hardening

**Files:**
- Modify: `apps/orchestrator/app/auth/voice.py`
- Modify: `apps/orchestrator/app/api/voice.py`
- Test: `apps/orchestrator/tests/test_voice_auth.py`

**Interfaces:**
- Consumes: `DeviceIdentity`, `resolve_device`/`ReadOnlyDeviceLookup`, `VoiceAuthUnavailable`; `auth_mode`; `DEVICE_COOKIE_NAME` from `app.auth.dependencies`.
- Produces:
  - `VOICE_AUTH_DETAIL = "invalid or missing device token"`
  - `def extract_http_token(request: Request) -> str | None`
  - `def get_device_lookup(app: FastAPI) -> DeviceLookup`
  - `def require_voice_http_device(request: Request) -> DeviceIdentity | None`
  - `MAX_SYNTH_TEXT_CHARS = 4000`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_voice_auth.py` with these fixtures/helpers and tests. Use `TestClient(create_voice_app(settings))` without a context manager so the TTS pre-warm lifespan does not run.

```python
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.voice.server import create_voice_app

TOKEN = "A" * 43


def _pair(conn, name="phone"):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo
    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


@pytest.fixture()
def voice_db_path(tmp_path):
    return tmp_path / "voice.db"


@pytest.fixture()
def voice_db(voice_db_path):
    conn = connect_db(voice_db_path)
    run_migrations(conn)
    yield conn
    conn.close()


@pytest.fixture()
def voice_token(voice_db):
    return _pair(voice_db)


def _worker(voice_db_path, **overrides):
    settings = Settings(db_path=str(voice_db_path), voice_auth="enforce", **overrides)
    return TestClient(create_voice_app(settings))


def test_health_stays_public(voice_db_path):
    assert _worker(voice_db_path).get("/health").status_code == 200


def test_synthesize_anonymous_returns_401_before_engine_load(
    voice_db_path, tmp_path, monkeypatch
):
    import app.api.voice as voice_module
    monkeypatch.setenv("POTAETO_AUDIO_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager",
        lambda engine="kokoro": pytest.fail("engine must not load"),
    )
    r = _worker(voice_db_path).post("/v1/voice/synthesize", json={"text": "hello"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["detail"] == "invalid or missing device token"
    assert "cache-control" not in r.headers
    assert list(tmp_path.glob("*.wav")) == []


def test_transcribe_anonymous_returns_401_not_400(voice_db_path, monkeypatch):
    import app.api.voice as voice_module
    stt = MagicMock()
    monkeypatch.setattr(voice_module, "get_stt", stt)
    r = _worker(voice_db_path).post("/v1/voice/transcribe")
    assert r.status_code == 401          # not 400 (missing file) or 422
    stt.assert_not_called()


def test_malformed_authorization_does_not_fall_back_to_cookie(
    voice_db_path, voice_token
):
    client = _worker(voice_db_path)
    client.cookies.set("potaeto_device", voice_token)
    r = client.post(
        "/v1/voice/synthesize",
        json={"text": "hello"},
        headers={"Authorization": "Basic abc"},
    )
    assert r.status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": ""},
        [("Authorization", "Bearer a"), ("Authorization", "Bearer b")],
    ],
)
def test_malformed_authorization_headers_are_rejected(
    voice_db_path, voice_token, headers
):
    assert _worker(voice_db_path).post(
        "/v1/voice/synthesize", json={"text": "hello"}, headers=headers
    ).status_code == 401


def test_unknown_missing_and_revoked_tokens_share_one_body(
    voice_db_path, voice_db, voice_token
):
    client = _worker(voice_db_path)
    body = client.post("/v1/voice/synthesize", json={"text": "x"}).json()
    unknown = client.post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {'B' * 43}"},
    )
    voice_db.execute("UPDATE devices SET revoked_at = datetime('now')")
    voice_db.commit()
    revoked = client.post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert unknown.status_code == revoked.status_code == 401
    assert unknown.json() == revoked.json() == body


def test_revoked_device_is_rejected_but_other_device_still_works(
    voice_db_path, voice_db, monkeypatch
):
    import app.api.voice as voice_module
    from app.auth.tokens import hash_token
    monkeypatch.setattr(voice_module, "get_parallel_tts_manager", _stub_manager())
    a = _pair(voice_db, "phone-a")
    b = _pair(voice_db, "phone-b")
    voice_db.execute(
        "UPDATE devices SET revoked_at = datetime('now') WHERE token_hash = ?",
        (hash_token(a),),
    )
    voice_db.commit()
    client = _worker(voice_db_path)
    assert client.post(
        "/v1/voice/synthesize", json={"text": "hi"},
        headers={"Authorization": f"Bearer {a}"},
    ).status_code == 401
    assert client.post(
        "/v1/voice/synthesize", json={"text": "hi"},
        headers={"Authorization": f"Bearer {b}"},
    ).status_code == 200


def test_synthesize_with_bearer_returns_private_audio(
    voice_db_path, voice_token, monkeypatch
):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_parallel_tts_manager", _stub_manager())
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "hello"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.headers["cache-control"] == "private, max-age=86400"


def test_synthesize_with_cookie_returns_200(voice_db_path, voice_token, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_parallel_tts_manager", _stub_manager())
    client = _worker(voice_db_path)
    client.cookies.set("potaeto_device", voice_token)
    assert client.post("/v1/voice/synthesize", json={"text": "hello"}).status_code == 200


def test_transcribe_with_bearer_returns_text(voice_db_path, voice_token, monkeypatch):
    import app.api.voice as voice_module
    stt = MagicMock()
    stt.transcribe.return_value = "hello from audio"
    monkeypatch.setattr(voice_module, "get_stt", lambda: stt)
    r = _worker(voice_db_path).post(
        "/v1/voice/transcribe",
        files={"file": ("a.wav", b"RIFF0000", "audio/wav")},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.json() == {"text": "hello from audio"}
    assert r.headers["cache-control"] == "no-store"


def test_oversized_transcribe_upload_is_413_before_stt(
    voice_db_path, voice_token, monkeypatch
):
    import app.api.voice as voice_module
    stt = MagicMock()
    monkeypatch.setattr(voice_module, "get_stt", lambda: stt)
    client = _worker(voice_db_path, voice_max_upload_bytes=16)
    r = client.post(
        "/v1/voice/transcribe",
        files={"file": ("a.wav", b"x" * 32, "audio/wav")},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 413
    stt.assert_not_called()


def test_oversized_synth_text_is_422_before_engine(
    voice_db_path, voice_token, monkeypatch
):
    import app.api.voice as voice_module
    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager",
        lambda engine="kokoro": pytest.fail("engine must not load"),
    )
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "a" * 4001},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 422


def test_stream_tts_post_requires_device(voice_db_path):
    assert _worker(voice_db_path).post(
        "/v1/voice/stream/tts", json={"text": "hello"}
    ).status_code == 401


def test_stream_tts_auth_is_checked_once(voice_db_path, voice_token, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager",
        lambda engine="kokoro": _stub_manager(),
    )

    calls: list[int] = []

    class _CountingLookup:
        def __init__(self, inner):
            self.inner = inner

        def resolve(self, token):
            calls.append(1)
            return self.inner.resolve(token)

    app = create_voice_app(
        Settings(db_path=str(voice_db_path), voice_auth="enforce")
    )
    app.state.voice_device_lookup = _CountingLookup(app.state.voice_device_lookup)
    r = TestClient(app).post(
        "/v1/voice/stream/tts", json={"text": "One. Two. Three."},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private"
    assert len(calls) == 1


def test_core_mounted_voice_router_requires_device(tmp_path):
    from app.main import create_app
    app = create_app(
        Settings(
            db_path=str(tmp_path / "core.db"),
            cookie_secure=False,
            voice_auth="enforce",
        )
    )
    client = TestClient(app)
    assert client.post(
        "/v1/voice/synthesize", json={"text": "hi"}
    ).status_code == 401


def test_cors_preflight_is_unauthenticated(voice_db_path):
    r = _worker(voice_db_path).options(
        "/v1/voice/synthesize",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert r.headers["access-control-allow-credentials"] == "true"
    assert "authorization" in r.headers["access-control-allow-headers"].lower()


def test_disallowed_origin_gets_no_cors_headers(voice_db_path):
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize",
        json={"text": "x"},
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 401
    assert "access-control-allow-origin" not in r.headers


def test_tauri_origin_is_allowed(voice_db_path):
    r = _worker(voice_db_path).options(
        "/v1/voice/synthesize",
        headers={
            "Origin": "tauri://localhost",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "tauri://localhost"


def test_bearer_denial_log_does_not_contain_the_token(voice_db_path, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="app.auth.voice")
    token = "Z" * 43
    r = _worker(voice_db_path).post(
        "/v1/voice/synthesize", json={"text": "x"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 401
    assert "auth=invalid" in caplog.text
    assert token not in caplog.text


def test_warn_mode_allows_anonymous_and_logs_missing(
    voice_db_path, caplog
):
    import logging
    caplog.set_level(logging.INFO, logger="app.auth.voice")
    client = TestClient(create_voice_app(
        Settings(db_path=str(voice_db_path), voice_auth="warn")
    ))
    r = client.post("/v1/voice/transcribe")
    assert r.status_code == 400          # handler reached; auth did not block
    assert "auth=missing" in caplog.text
    assert "mode=warn" in caplog.text


def test_warn_mode_logs_ok_without_the_token(
    voice_db_path, voice_token, caplog, monkeypatch
):
    import logging
    import app.api.voice as voice_module
    caplog.set_level(logging.INFO, logger="app.auth.voice")
    monkeypatch.setattr(
        voice_module, "get_parallel_tts_manager",
        lambda engine="kokoro": _stub_manager(),
    )
    client = TestClient(create_voice_app(
        Settings(db_path=str(voice_db_path), voice_auth="warn")
    ))
    r = client.post(
        "/v1/voice/synthesize", json={"text": "hello"},
        headers={"Authorization": f"Bearer {voice_token}"},
    )
    assert r.status_code == 200
    assert "auth=ok" in caplog.text
    assert voice_token not in caplog.text


def test_missing_database_fails_closed_with_503(tmp_path):
    client = TestClient(create_voice_app(
        Settings(db_path=str(tmp_path / "missing.db"), voice_auth="enforce")
    ))
    r = client.post(
        "/v1/voice/synthesize", json={"text": "x"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"
    assert "cache-control" not in r.headers
```

Define the two test helpers above the tests:

```python
import tempfile
from pathlib import Path


class _StubEngine:
    engine_name = "kokoro"
    sample_rate = 24000
    model_loaded = False


class _StubManager:
    def __init__(self) -> None:
        self.engine = _StubEngine()

    def cache_path_for(self, text, *, voice, speed, steps):
        return Path(tempfile.gettempdir()) / "unused-voice-auth.wav"

    def synthesize_parallel_pcm(self, text, *, voice, speed, steps=None):
        return b"\x00\x00" * 8

    async def stream_text_chunks(self, text, **kwargs):
        first = text.split(".")[0].strip()
        yield f"{first}.", b"\x00\x00" * 8


def _stub_manager() -> _StubManager:
    return _StubManager()
```

`_stub_manager()` never touches a model or writes a cache file, so a passing 200 proves the route ran but no engine loaded.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_auth.py -v`
Expected: FAIL on missing `require_voice_http_device`, 200/400 instead of 401, `public` cache header, and 422/413.

- [ ] **Step 3: Implement extraction, dependencies, and route hardening**

In `app/auth/voice.py`:

- `extract_http_token`: if `Authorization` is present and non-empty, accept only `Bearer <non-empty>`; otherwise return `None` (no cookie fallback for a malformed header). If the header is absent/empty, return `request.cookies.get(DEVICE_COOKIE_NAME)`.
- `get_device_lookup(app)`: return `app.state.voice_device_lookup` when present, else wrap `app.state.db` in `SharedConnectionLookup`, else raise `VoiceAuthUnavailable`.
- `_authorize(app, token, transport)`: log `voice auth=<ok|missing|invalid> mode=<mode> transport=<http|ws>`; on `VoiceAuthUnavailable`, log `auth=unavailable` and raise `HTTPException(503, detail="voice authentication unavailable", headers={"Retry-After": "5"})`; on missing/invalid in `enforce`, raise `HTTPException(401, detail=VOICE_AUTH_DETAIL, headers={"WWW-Authenticate": "Bearer"})`; otherwise return `None`.
- `require_voice_http_device(request: Request)` calls `_authorize(request.app, extract_http_token(request), "http")`.
- Never include the path or query in these logs.

In `app/api/voice.py`:

- Import `Depends`, `require_voice_http_device`.
- Add `dependencies=[Depends(require_voice_http_device)]` to `POST /synthesize`, `POST /transcribe`, `POST /stream/tts`.
- `MAX_SYNTH_TEXT_CHARS = 4000`; `SynthesizeRequest.text` gets `max_length=MAX_SYNTH_TEXT_CHARS`.
- `synthesize`: `Cache-Control` becomes `private, max-age=86400`.
- `stream_tts_post`: add `"Cache-Control": "private"` to the response headers.
- `transcribe` signature becomes `async def transcribe(request: Request, response: Response, file: Annotated[UploadFile | None, File()] = None, audio: Annotated[UploadFile | None, File()] = None) -> dict[str, str]`. Set `limit = request.app.state.settings.voice_max_upload_bytes`; read at most `limit + 1` bytes with `await upload.read(limit + 1)`; over the cap raise `HTTPException(413, detail="audio upload exceeds limit")` before writing the temp file or calling STT; set `response.headers["Cache-Control"] = "no-store"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_auth.py tests/test_voice.py tests/test_streaming_voice.py -v`
Expected: PASS. Existing anonymous tests pass because the default mode is `warn`.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/auth/voice.py \
        apps/orchestrator/app/api/voice.py \
        apps/orchestrator/tests/test_voice_auth.py
git commit -m "feat(voice): require a device on voice HTTP routes"
```

---

### Task 5: WebSocket authentication

**Files:**
- Modify: `apps/orchestrator/app/auth/voice.py`
- Modify: `apps/orchestrator/app/api/voice.py` (three WebSocket handlers)
- Test: `apps/orchestrator/tests/test_voice_ws_auth.py`

**Interfaces:**
- Produces:
  - `VOICE_WS_SUBPROTOCOL = "potaeto.v1"`
  - `def parse_ws_subprotocol_token(header: str) -> str | None`
  - `def extract_ws_token(websocket: WebSocket) -> str | None`
  - `def require_voice_ws_device(websocket: WebSocket) -> DeviceIdentity | None`
  - `async def accept_voice_websocket(websocket: WebSocket) -> None`

- [ ] **Step 1: Write the failing tests**

```python
# apps/orchestrator/tests/test_voice_ws_auth.py
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from app.config import Settings
from app.db.connection import connect_db, run_migrations
from app.voice.server import create_voice_app


def _pair(conn, name="phone"):
    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo
    if UserRepo(conn).get("u1") is None:
        UserRepo(conn).create("u1", user_id="u1")
    svc = PairingService(conn)
    return svc.exchange(svc.create_code("u1"), name).token


@pytest.fixture()
def ws_db_path(tmp_path):
    return tmp_path / "voice.db"


@pytest.fixture()
def ws_token(ws_db_path):
    conn = connect_db(ws_db_path)
    run_migrations(conn)
    token = _pair(conn)
    conn.close()
    return token


@pytest.fixture()
def ws_client(ws_db_path):
    return TestClient(create_voice_app(
        Settings(db_path=str(ws_db_path), voice_auth="enforce")
    ))


def _stt_manager():
    from app.voice.streaming_stt import StreamingSttManager
    mock_stt = MagicMock()
    mock_stt.transcribe.return_value = "simulated live speech"
    manager = StreamingSttManager(fallback_stt_runner=mock_stt, chunk_interval_sec=0.1)
    manager._recognizer = None
    manager._initialized = True
    return manager


def test_ws_stt_anonymous_is_denied_without_creating_session(ws_client, monkeypatch):
    import app.api.voice as voice_module
    manager = MagicMock()
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", lambda: manager)
    with pytest.raises(WebSocketDenialResponse) as exc:
        with ws_client.websocket_connect("/v1/voice/stream/stt"):
            pass
    assert exc.value.status_code == 401
    manager.create_session.assert_not_called()


def test_ws_stt_accepts_subprotocol_token_and_streams(ws_client, ws_token, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=["potaeto.v1", ws_token]
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"
        ws.send_bytes(b"\x00\x00" * 4000)
        assert ws.receive_json()["type"] == "partial"
        ws.send_text(json.dumps({"type": "flush"}))
        assert ws.receive_json()["type"] == "final"


def test_ws_accepts_bearer_header(ws_client, ws_token, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt",
        headers={"Authorization": f"Bearer {ws_token}"},
        subprotocols=["potaeto.v1"],
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"


def test_ws_accepts_device_cookie(ws_client, ws_token, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    ws_client.cookies.set("potaeto_device", ws_token)
    with ws_client.websocket_connect(
        "/v1/voice/stream/stt", subprotocols=["potaeto.v1"]
    ) as ws:
        assert ws.accepted_subprotocol == "potaeto.v1"


@pytest.mark.parametrize(
    "subprotocols",
    [
        ["potaeto.v1", "short"],
        ["potaeto.v1"],
        ["v2", "A" * 43],
    ],
)
def test_malformed_subprotocol_is_denied(ws_client, subprotocols):
    with pytest.raises(WebSocketDenialResponse) as exc:
        with ws_client.websocket_connect(
            "/v1/voice/stream/stt", subprotocols=subprotocols
        ):
            pass
    assert exc.value.status_code == 401


def test_ws_tts_anonymous_is_denied_without_manager(ws_client, monkeypatch):
    import app.api.voice as voice_module
    factory = MagicMock()
    monkeypatch.setattr(voice_module, "get_streaming_tts_manager", factory)
    with pytest.raises(WebSocketDenialResponse):
        with ws_client.websocket_connect("/v1/voice/stream/tts"):
            pass
    factory.assert_not_called()


def test_ws_duplex_anonymous_never_constructs_session(ws_client, monkeypatch):
    import app.api.voice as voice_module
    factory = MagicMock()
    monkeypatch.setattr(voice_module, "_duplex_session_factory", factory)
    try:
        with pytest.raises(WebSocketDenialResponse):
            with ws_client.websocket_connect("/v1/voice/duplex"):
                pass
        factory.assert_not_called()
    finally:
        voice_module._duplex_session_factory = None


def test_ws_token_in_query_string_is_ignored(ws_client, ws_token):
    with pytest.raises(WebSocketDenialResponse):
        with ws_client.websocket_connect(f"/v1/voice/stream/stt?token={ws_token}"):
            pass


def test_warn_mode_accepts_anonymous_websocket(ws_db_path, monkeypatch):
    import app.api.voice as voice_module
    monkeypatch.setattr(voice_module, "get_streaming_stt_manager", _stt_manager)
    client = TestClient(create_voice_app(
        Settings(db_path=str(ws_db_path), voice_auth="warn")
    ))
    with client.websocket_connect("/v1/voice/stream/stt") as ws:
        assert ws.accepted_subprotocol is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_ws_auth.py -v`
Expected: FAIL — anonymous sockets are accepted and sessions are created; query token is ignored but the socket still opens.

- [ ] **Step 3: Implement WebSocket auth**

`parse_ws_subprotocol_token` splits the header on commas, strips entries, requires `potaeto.v1` in the list, takes the entry immediately after it, and accepts it only if it matches `^[A-Za-z0-9_-]{43}$`. Return `None` for a missing marker, missing token, wrong order, or invalid alphabet/length. Never look at `websocket.query_params`.

`extract_ws_token`: same strict Authorization rule as HTTP, then the device cookie, then the subprotocol.

`require_voice_ws_device(websocket)` calls `_authorize(websocket.app, extract_ws_token(websocket), "ws")`.

Add `dependencies=[Depends(require_voice_ws_device)]` to all three WebSocket decorators. Replace each `await websocket.accept()` with `await accept_voice_websocket(websocket)`:

```python
offered = websocket.scope.get("subprotocols") or []
await websocket.accept(
    subprotocol=VOICE_WS_SUBPROTOCOL if VOICE_WS_SUBPROTOCOL in offered else None
)
```

Do not add a first-message `{"type":"auth"}` path. Do not accept then close; the dependency must deny before `accept()`. This environment was verified to surface `WebSocketDenialResponse(401)` from `TestClient`, and uvicorn supports the ASGI WebSocket Denial Response extension. If a deployment ever answers `101` for an anonymous socket, stop the rollout and fix the server/proxy; do not substitute an accept-then-close path.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_voice_ws_auth.py tests/test_streaming_voice.py tests/test_duplex_voice.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/auth/voice.py \
        apps/orchestrator/app/api/voice.py \
        apps/orchestrator/tests/test_voice_ws_auth.py
git commit -m "feat(voice): authenticate voice websockets before accept"
```

---

### Task 6: Device listing and revocation CLI

**Files:**
- Modify: `apps/orchestrator/app/db/repositories/devices.py`
- Modify: `apps/orchestrator/app/cli.py`
- Test: `apps/orchestrator/tests/test_cli.py`

**Interfaces:**
- Produces:
  - `DeviceRepo.revoke(self, device_id: str) -> bool` (true only when a row changed)
  - `def list_devices(*, db_path: str | os.PathLike[str] | None = None) -> list[Device]`
  - `def revoke_device(device_id: str, *, db_path: str | os.PathLike[str] | None = None) -> bool`
  - CLI: `devices [--db PATH] [--json]`, `revoke-device DEVICE_ID [--db PATH] [--json]`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_cli.py`:

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_cli.py -v`
Expected: FAIL — `devices` is not a valid subcommand.

- [ ] **Step 3: Implement the repo method and CLI commands**

`DeviceRepo.revoke`:

```python
def revoke(self, device_id: str) -> bool:
    with transaction(self.conn):
        cur = self.conn.execute(
            "UPDATE devices SET revoked_at = datetime('now') "
            "WHERE id = ? AND revoked_at IS NULL",
            (device_id,),
        )
    return cur.rowcount > 0
```

`list_devices` opens `connect_db`, runs migrations, returns `DeviceRepo(conn).list()`, and closes. `revoke_device` does the same and calls `revoke`. JSON rows contain only `id`, `user_id`, `name`, `last_seen`, `created_at`, `revoked_at`. Human output is one tab-separated line per device. `revoke-device` prints `device <id> not found or already revoked` and returns `1` when `revoke` returns false. Do not print `token_hash` in any mode.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd apps/orchestrator && .venv/bin/python -m pytest tests/test_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/db/repositories/devices.py \
        apps/orchestrator/app/cli.py \
        apps/orchestrator/tests/test_cli.py
git commit -m "feat(cli): list and revoke paired devices"
```

---

### Task 7: Client credentials and re-pair surfacing

**Files:**
- Create: `src/lib/voice/auth.ts`, `src/lib/voice/auth.test.ts`
- Create: `src/lib/voice/transcribe.ts`, `src/lib/voice/transcribe.test.ts`
- Create: `src/components/chat/VoiceInputButton.test.tsx`
- Modify: `src/lib/voice/streaming-speech.ts`, `speech.ts`, `hands-free-controller.ts`, `duplex-client.ts`, `streaming-stt.ts`, `gapless-audio.ts`
- Modify: `src/components/chat/VoiceInputButton.tsx`, `VoiceAmbientOrb.tsx`
- Modify: `src/app/(app)/chat/[entityId]/ChatUI.tsx`
- Modify: `src/lib/voice/streaming-speech.test.ts`, `speech.test.ts`, `hands-free-controller.test.ts`, `duplex-client.test.ts`, `streaming-voice.test.ts`, `src/components/chat/VoiceAmbientOrb.test.tsx`

**Interfaces:**
- Produces:
  - `VOICE_WS_SUBPROTOCOL = "potaeto.v1"`, `VOICE_TOKEN_STORAGE_KEY = "potaeto_device_token"`, `VOICE_AUTH_REQUIRED_MESSAGE`
  - `class VoiceAuthError extends Error`
  - `getVoiceToken(explicit?: string): string | null`
  - `voiceAuthHeaders(explicit?: string): Record<string, string>`
  - `voiceRequestInit(init?: RequestInit, explicit?: string): RequestInit`
  - `voiceWebSocketProtocols(explicit?: string): string[]`
  - `voiceWebSocketUrl(baseUrl: string | undefined, path: string): string`
  - `voiceAuthErrorFor(response: Response): VoiceAuthError | null`
  - `surfaceVoiceAuthError(onAuthError?: (message: string) => void): void`
  - `postVoiceTranscribe(blob: Blob, options?: TranscribeOptions): Promise<string>`, where `TranscribeOptions` is `{ baseUrl?: string; token?: string; fetchImpl?: typeof fetch; filename?: string }`; `baseUrl` defaults to `resolveCoreBaseUrl()`.
  - `SpeechOptions.onAuthError?: (message: string) => void`
  - `HandsFreeVoiceControllerOptions.onAuthError?: (message: string) => void`

- [ ] **Step 1: Write the failing helper and transcribe tests**

```typescript
// src/lib/voice/auth.test.ts
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  VOICE_AUTH_REQUIRED_MESSAGE,
  VOICE_WS_SUBPROTOCOL,
  VoiceAuthError,
  getVoiceToken,
  surfaceVoiceAuthError,
  voiceAuthErrorFor,
  voiceAuthHeaders,
  voiceRequestInit,
  voiceWebSocketProtocols,
  voiceWebSocketUrl,
} from './auth';

beforeEach(() => {
  localStorage.clear();
});

describe('voice auth helpers', () => {
  it('prefers an explicit token over localStorage', () => {
    localStorage.setItem('potaeto_device_token', 'stored-token');
    expect(getVoiceToken('explicit')).toBe('explicit');
    expect(getVoiceToken()).toBe('stored-token');
  });

  it('returns no bearer header without a token', () => {
    expect(voiceAuthHeaders()).toEqual({});
  });

  it('adds bearer and credentials include to request init', () => {
    const init = voiceRequestInit(
      { method: 'POST', headers: { 'Content-Type': 'application/json' } },
      'tok'
    );
    expect(init.credentials).toBe('include');
    expect(new Headers(init.headers).get('authorization')).toBe('Bearer tok');
    expect(new Headers(init.headers).get('content-type')).toBe('application/json');
  });

  it('offers the marker first and the token second', () => {
    expect(voiceWebSocketProtocols(undefined)).toEqual([VOICE_WS_SUBPROTOCOL]);
    expect(voiceWebSocketProtocols('tok')).toEqual([VOICE_WS_SUBPROTOCOL, 'tok']);
  });

  it('never puts a token in a websocket URL', () => {
    localStorage.setItem('potaeto_device_token', 'tok');
    const url = voiceWebSocketUrl('https://core.example', '/v1/voice/duplex');
    expect(url).toBe('wss://core.example/v1/voice/duplex');
    expect(url).not.toContain('token=');
  });

  it('maps 401 to a re-pair error only', () => {
    expect(voiceAuthErrorFor(new Response(null, { status: 401 }))).toBeInstanceOf(
      VoiceAuthError
    );
    expect(voiceAuthErrorFor(new Response(null, { status: 500 }))).toBeNull();
  });

  it('surfaces the re-pair message through a callback', () => {
    const onAuthError = vi.fn();
    surfaceVoiceAuthError(onAuthError);
    expect(onAuthError).toHaveBeenCalledWith(VOICE_AUTH_REQUIRED_MESSAGE);
  });
});
```

```typescript
// src/lib/voice/transcribe.test.ts
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { VoiceAuthError } from './auth';
import { postVoiceTranscribe } from './transcribe';

beforeEach(() => {
  localStorage.setItem('potaeto_device_token', 'device-token');
});

describe('postVoiceTranscribe', () => {
  it('uploads with credentials include and the bearer header', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ text: ' hello ' }), {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    );
    const text = await postVoiceTranscribe(new Blob(['x']), {
      baseUrl: 'http://127.0.0.1:8010',
      fetchImpl: fetchMock,
    });
    expect(text).toBe('hello');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('http://127.0.0.1:8010/v1/voice/transcribe');
    expect(init.credentials).toBe('include');
    expect(new Headers(init.headers).get('authorization')).toBe('Bearer device-token');
    expect(init.body).toBeInstanceOf(FormData);
  });

  it('throws VoiceAuthError on 401', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 401 }));
    await expect(
      postVoiceTranscribe(new Blob(['x']), { fetchImpl: fetchMock })
    ).rejects.toBeInstanceOf(VoiceAuthError);
  });
});
```

Add these caller tests:

- `streaming-speech.test.ts` — `it('sends bearer and credentials on every sentence request')`: stub `fetch` 200 with an empty PCM stream; `startStream()`, push `"One. Two."`, flush; for every `fetch` call assert `init.credentials === 'include'` and `Authorization === 'Bearer ...'`.
- `streaming-speech.test.ts` — `it('stops without WAV fallback when the second sentence returns 401')`: `maxPrefetch: 1`; first fetch 200 with PCM, second 401; assert `fallback.player.startStream` not called, `onAuthError` called once with `VOICE_AUTH_REQUIRED_MESSAGE`, `flush()` resolves.
- `speech.test.ts` — `it('sends bearer and credentials on synthesize requests')`.
- `hands-free-controller.test.ts` — `it('sends bearer and credentials on transcribe')` calling `(controller as unknown as { transcribeAudio(b: Blob): Promise<void> }).transcribeAudio(new Blob(['x']))` with `customFetch`; and `it('reports VoiceAuthError without calling onError as an unknown failure')`.
- `duplex-client.test.ts` — replace the three URL expectations in `it('resolves duplex WebSocket URL correctly from http and https bases')` with:
  ```typescript
  expect(resolveDuplexWsUrl('http://127.0.0.1:8010')).toBe('ws://127.0.0.1:8010/v1/voice/duplex');
  expect(resolveDuplexWsUrl('https://api.potaeto.internal')).toBe('wss://api.potaeto.internal/v1/voice/duplex');
  expect(resolveDuplexWsUrl('http://127.0.0.1:8010')).not.toContain('token=');
  ```
  Add `it('offers the device token as a subprotocol')` and capture the constructor's second argument in `MockWebSocket` (`constructor(public url: string, public protocols?: string[])`); assert `protocols` equals `['potaeto.v1', 'token-abc']`.
- `streaming-voice.test.ts` — capture `protocols` in `MockWebSocket`; assert `['potaeto.v1', 'tok']` for both `StreamingSttClient` and `StreamingTtsClient`.
- `VoiceInputButton.test.tsx` — mock `@/lib/voice/transcribe`; mock `MediaRecorder`/`getUserMedia`; click to record and stop; assert `postVoiceTranscribe` was called with the recorded blob.
- `VoiceAmbientOrb.test.tsx` — same helper assertion for the orb.

- [ ] **Step 2: Run tests to verify they fail**

Run: `npm test -- src/lib/voice/auth.test.ts src/lib/voice/transcribe.test.ts src/lib/voice/duplex-client.test.ts src/lib/voice/streaming-speech.test.ts`
Expected: FAIL (`Cannot find module './auth'`, `./transcribe`; query-token assertion still passes).

- [ ] **Step 3: Implement the helpers and update every caller**

`auth.ts`:

- `getVoiceToken` trims the explicit value, then reads `localStorage[VOICE_TOKEN_STORAGE_KEY]` inside `try/catch`.
- `voiceRequestInit` copies `init.headers` into `new Headers(...)`, adds `Authorization` only when a token exists and the header is not already set, and forces `credentials: 'include'`.
- `voiceWebSocketProtocols` always returns the marker; appends the token only when present.
- `voiceWebSocketUrl` resolves an explicit base, then `resolveCoreBaseUrl()`, then `window.location.origin`, then `DEFAULT_REMOTE_CORE_URL`; converts `http(s)` to `ws(s)`, trims trailing slashes, and appends `path` once.
- `surfaceVoiceAuthError(onAuthError)`: call the callback if given; otherwise `console.warn('[voice] ' + VOICE_AUTH_REQUIRED_MESSAGE)` and dispatch `window.dispatchEvent(new CustomEvent('potaeto:voice-auth-required', { detail: { message } }))`.

`transcribe.ts` builds `FormData` with field `file`, resolves the base URL as `options.baseUrl ?? resolveCoreBaseUrl()` (trimmed of trailing slashes), calls `fetchImpl ?? fetch` with `voiceRequestInit`, throws `VoiceAuthError` on 401, throws `Error("transcribe failed: <status>")` on other non-OK, and returns `data.text?.trim() ?? ''`.

Caller changes:

- `streaming-speech.ts`: `requestSentence` uses `voiceRequestInit`; `consumeLoop` checks `response?.status === 401` **before** `activateFallback`, calls `surfaceVoiceAuthError(this.options.onAuthError)`, resolves the drain, and returns. `startStream` resets the auth flag. No `streamingSpeechPlayer` instance change.
- `speech.ts`: `startStream` tracks an `authFailed` local; the 401 path sets it, calls `surfaceVoiceAuthError`, and returns `null`; the queue loop breaks on `authFailed` instead of calling `tryWebSpeech`. `playServerAudio` handles 401 the same way and returns `false`.
- `hands-free-controller.ts`: replace the inline `fetch`/`FormData` block with `postVoiceTranscribe(wavBlob, { baseUrl, token: this.options.authToken, fetchImpl: this.options.customFetch, filename: 'speech.wav' })`; keep the existing `[...]`/`(…)`/`♪` hallucination cleanup on the returned text; on `VoiceAuthError` call `surfaceVoiceAuthError(this.options.onAuthError)` and do not treat it as a generic error.
- `VoiceInputButton.tsx` and `VoiceAmbientOrb.tsx`: replace the inline transcribe `fetch` with `postVoiceTranscribe(audioBlob, { baseUrl, filename: 'speech.webm' })`; on `VoiceAuthError` call `surfaceVoiceAuthError()`; keep the existing `onTranscript` behavior.
- `duplex-client.ts`: `resolveDuplexWsUrl(baseUrl?: string)` uses `voiceWebSocketUrl`; `connectWebSocket` passes `voiceWebSocketProtocols(this.options.authToken)` as the second constructor argument. Remove the query-token branch entirely.
- `streaming-stt.ts`: keep the custom `wsUrl` override; otherwise use `voiceWebSocketUrl(undefined, '/v1/voice/stream/stt')`; connect with `voiceWebSocketProtocols(options.authToken)`.
- `gapless-audio.ts`: add `authToken?: string` to `StreamingTtsOptions`; connect `StreamingTtsClient` with `voiceWebSocketProtocols(options.authToken)`.
- `ChatUI.tsx`: add `const [voiceAuthMessage, setVoiceAuthMessage] = useState<string | null>(null);`; listen for the event:
  ```tsx
  useEffect(() => {
    const onAuthRequired = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail;
      setVoiceAuthMessage(detail?.message ?? VOICE_AUTH_REQUIRED_MESSAGE);
    };
    window.addEventListener('potaeto:voice-auth-required', onAuthRequired);
    return () => window.removeEventListener('potaeto:voice-auth-required', onAuthRequired);
  }, []);
  ```
  Render the banner as the first child of the top-level fragment so it appears in both voice and classic views:
  ```tsx
  {voiceAuthMessage && (
    <div role="alert" className="fixed left-1/2 top-2 z-50 -translate-x-1/2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 shadow dark:text-amber-300">
      <span>{voiceAuthMessage}</span>
      <button type="button" className="ml-3 font-semibold" onClick={() => setVoiceAuthMessage(null)}>
        Dismiss
      </button>
    </div>
  )}
  ```
  Pass `onAuthError: setVoiceAuthMessage` into `new StreamingSpeechPlayer({...})` and the `HandsFreeVoiceController({...})` options. Import `VOICE_AUTH_REQUIRED_MESSAGE` from `@/lib/voice/auth`. Do not regenerate audio or retry automatically.

- [ ] **Step 4: Run tests, typecheck, and lint**

Run:
```bash
npm test -- src/lib/voice src/components/chat/VoiceAmbientOrb.test.tsx src/components/chat/VoiceInputButton.test.tsx
npx tsc --noEmit
npx eslint src/lib/voice src/components/chat/VoiceInputButton.tsx src/components/chat/VoiceAmbientOrb.tsx "src/app/(app)/chat/[entityId]/ChatUI.tsx"
```
Expected: all tests pass; no TypeScript errors; no new lint errors.

- [ ] **Step 5: Commit**

```bash
git add src/lib/voice src/components/chat/VoiceInputButton.tsx \
        src/components/chat/VoiceInputButton.test.tsx \
        src/components/chat/VoiceAmbientOrb.tsx \
        src/components/chat/VoiceAmbientOrb.test.tsx \
        "src/app/(app)/chat/[entityId]/ChatUI.tsx"
git commit -m "fix(voice): send device credentials from every voice client"
```

---

### Task 8: Deploy and rollout runbook

**Files:**
- Modify: `deploy/README.md` (add `POTAETO_VOICE_AUTH` to the environment section and a short "Voice auth rollout" block)

**Interfaces:**
- Consumes: `POTAETO_VOICE_AUTH` (Task 2), worker factory (Task 3), HTTP/WS deps (Tasks 4-5), clients (Task 7).
- Produces: a production sequence with evidence gates. No Caddyfile change is required; Caddy already passes headers and `/v1/voice/*` to `8012`.

- [ ] **Step 1: Pre-flight from a clean tree**

```bash
cd apps/orchestrator && .venv/bin/python -m pytest -q
cd ../.. && npm test && npx tsc --noEmit
```
Expected: all pass. Do not deploy with a failing tree.

- [ ] **Step 2: Build the static client and the APK before enforcing**

```bash
NEXT_PUBLIC_CORE_URL= npm run build
npx tauri android build --apk
ls src-tauri/gen/android/app/build/outputs/apk/release/*.apk
```
Expected: `out/` exists and one release APK is listed. The static export updates on reload; the APK does not, which is why this precedes enforcement.

- [ ] **Step 3: Deploy the worker in `warn`**

Add to the `EnvironmentFile` the units actually load (repo docs use `/opt/potaeto/.env`, mode `0600`):

```dotenv
POTAETO_VOICE_AUTH=warn
```

Then sync and restart both services (the core also mounts the voice router):

```bash
sudo rsync -a --delete --exclude .git --exclude .next --exclude node_modules \
  --exclude .venv --exclude .env --exclude data --exclude backups --exclude exports \
  --exclude .superpowers --exclude legacy --exclude supabase --exclude __pycache__ \
  ./ /opt/potaeto/
sudo systemctl restart potaeto-voice potaeto-core
sudo systemctl is-active potaeto-voice potaeto-core
```
Expected: both `active`. If the host runs the units in the user scope, use `systemctl --user`/`journalctl --user` consistently instead; do not mix scopes.

- [ ] **Step 4: Install the APK and exercise every voice surface**

```bash
adb install -r src-tauri/gen/android/app/build/outputs/apk/release/*.apk
```
On the phone, exercise: mic button, hands-free toggle, chat auto-speak (streamed), Voice Studio preview (WAV fallback), and the duplex path. The duplex client is not wired into the UI today, so its end-to-end evidence is the authenticated 101 probe in Step 7 plus `tests/test_voice_ws_auth.py`; still exercise the wired surfaces on the phone. Confirm audio plays.

- [ ] **Step 5: Observe `auth=missing` for 24-48 hours**

```bash
journalctl -u potaeto-voice --since "48 hours ago" \
  | grep -o 'voice auth=[a-z]*' | sort | uniq -c
```
Expected: `auth=missing 0`, `auth=ok` greater than zero. If `auth=missing` is non-zero, identify the surface from the phone and update/rebuild before enforcing. Never inspect headers or tokens.

- [ ] **Step 6: Flip to `enforce`**

Edit the same `EnvironmentFile` and replace the line (or add it if absent):

```dotenv
POTAETO_VOICE_AUTH=enforce
```

```bash
sudo systemctl restart potaeto-voice potaeto-core
sudo systemctl is-active potaeto-voice potaeto-core
```

- [ ] **Step 7: Verify 401, 200, and the WebSocket handshake**

Use a token from a password manager in an environment variable; do not paste it on a command line that is logged:

```bash
read -rs POTAETO_DEVICE_TOKEN
# anonymous HTTP: expect 401
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  http://127.0.0.1:8012/v1/voice/synthesize \
  -H 'Content-Type: application/json' -d '{"text":"auth probe"}'
# authenticated HTTP: expect 200 and a private cache header
curl -s -D - -o /dev/null -X POST http://127.0.0.1:8012/v1/voice/synthesize \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $POTAETO_DEVICE_TOKEN" \
  -d '{"text":"auth probe"}' | grep -iE '^(HTTP|cache-control)'
# anonymous WS: expect 401
curl -s -i --max-time 3 -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
  http://127.0.0.1:8012/v1/voice/stream/stt | head -1
# authenticated WS: expect 101 and Sec-WebSocket-Protocol: potaeto.v1
curl -s -i --max-time 3 -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
  -H "Sec-WebSocket-Protocol: potaeto.v1, $POTAETO_DEVICE_TOKEN" \
  http://127.0.0.1:8012/v1/voice/stream/stt | grep -iE '^(HTTP|sec-websocket-protocol)'
unset POTAETO_DEVICE_TOKEN
```
Repeat the anonymous and authenticated checks through Caddy on `http://<host>:8080` to prove the proxy preserves both headers.

- [ ] **Step 8: Verify no token reached logs or query strings**

```bash
journalctl -u potaeto-voice --since "<deploy timestamp>" | grep -c 'token='
```
Expected: `0`. Also confirm `journalctl` contains `voice auth=ok` and `voice auth=missing` lines but no bearer values.

- [ ] **Step 9: Tighten database file modes and record rollback**

```bash
sudo chgrp potaeto /opt/potaeto/data/potaeto.db /opt/potaeto/data/potaeto.db-wal /opt/potaeto/data/potaeto.db-shm 2>/dev/null || true
sudo chmod 640 /opt/potaeto/data/potaeto.db /opt/potaeto/data/potaeto.db-wal /opt/potaeto/data/potaeto.db-shm 2>/dev/null || true
ls -l /opt/potaeto/data/potaeto.db*
```
Rollback is one line: set `POTAETO_VOICE_AUTH=warn`, restart both units, and re-run Step 7. No code rollback is needed.

`0600`/`0640` is a point-in-time hygiene fix: a restart may recreate `-wal`/`-shm` with the service umask. Reapply after a restore, or set `UMask=0027` in the unit as part of the deferred systemd-hardening follow-up.

- [ ] **Step 10: Commit the doc change**

```bash
git add deploy/README.md
git commit -m "docs(deploy): document the voice auth rollout"
```

---

### Task 9: Full verification matrix, latency, and log hygiene

**Files:**
- Test: `apps/orchestrator/tests/test_voice_auth.py`, `tests/test_voice_ws_auth.py`, `tests/test_device_lookup.py` (add the latency test)
- No production code changes expected. If a matrix row fails, fix it in the owning task and re-run that task's suite.

**Interfaces:**
- Consumes: everything from Tasks 1-7.
- Produces: the evidence table required by the spec and research §6.3.

- [ ] **Step 1: Add the latency test**

```python
# apps/orchestrator/tests/test_device_lookup.py
import statistics
import time


def test_read_only_lookup_p99_stays_under_the_ci_budget(tmp_path):
    from app.auth.device_lookup import ReadOnlyDeviceLookup

    path = tmp_path / "latency.db"
    conn = connect_db(path)
    run_migrations(conn)
    token = _pair(conn)
    conn.close()

    lookup = ReadOnlyDeviceLookup(path)
    samples = []
    for _ in range(200):
        started = time.perf_counter()
        assert lookup.resolve(token) is not None
        samples.append((time.perf_counter() - started) * 1000.0)
    samples.sort()
    p99 = samples[int(len(samples) * 0.99) - 1]
    # Production budget is p50 < 0.5 ms / p99 < 2 ms. CI keeps a wide guard
    # against catastrophic regressions (file lock, full scan, reconnect storm).
    assert statistics.median(samples) < 5.0
    assert p99 < 50.0
```

`test_device_lookup.py` must import `connect_db` and `run_migrations` for this test.

- [ ] **Step 2: Run the full backend suite**

```bash
cd apps/orchestrator
.venv/bin/python -m pytest \
  tests/test_device_lookup.py \
  tests/test_voice_auth_config.py \
  tests/test_voice_readonly_db.py \
  tests/test_voice_auth.py \
  tests/test_voice_ws_auth.py \
  tests/test_cli.py \
  tests/test_auth.py \
  tests/test_voice.py \
  tests/test_streaming_voice.py \
  tests/test_duplex_voice.py \
  tests/test_voice_cors.py \
  -v
.venv/bin/ruff check app tests
```
Expected: all pass; no ruff findings in touched files. If ruff reports findings that predate this branch, record them in the report and do not fix unrelated code.

- [ ] **Step 3: Run the full frontend suite and typecheck**

```bash
npm test
npx tsc --noEmit
```
Expected: all pass.

- [ ] **Step 4: Confirm the research §6.3 matrix**

| # | Case | Test | Expected |
|---|---|---|---|
| 1 | Anonymous `POST /synthesize` | `test_synthesize_anonymous_returns_401_before_engine_load` | 401, `WWW-Authenticate: Bearer`, no engine, no cache file |
| 2 | Valid bearer synth | `test_synthesize_with_bearer_returns_private_audio` | 200, `audio/wav`, `private` |
| 3 | Valid cookie synth | `test_synthesize_with_cookie_returns_200` | 200 |
| 4 | Anonymous transcribe | `test_transcribe_anonymous_returns_401_not_400` | 401 |
| 5 | Valid bearer transcribe | `test_transcribe_with_bearer_returns_text` | 200 `text` |
| 6 | Unknown token | `test_unknown_missing_and_revoked_tokens_share_one_body` | 401, identical body |
| 7 | Revoked device | `test_revoked_device_is_rejected_but_other_device_still_works` | A 401, B 200 |
| 8 | Malformed header | `test_malformed_authorization_headers_are_rejected`, `test_malformed_authorization_does_not_fall_back_to_cookie` | 401 |
| 9 | CORS preflight | `test_cors_preflight_is_unauthenticated` | 200, no auth |
| 10 | Disallowed origin | `test_disallowed_origin_gets_no_cors_headers` | no ACAO, 401 |
| 11 | Anonymous STT WS | `test_ws_stt_anonymous_is_denied_without_creating_session` | denied, no session |
| 12 | Subprotocol STT | `test_ws_stt_accepts_subprotocol_token_and_streams` | 101 + `potaeto.v1` |
| 13 | Anonymous TTS WS | `test_ws_tts_anonymous_is_denied_without_manager` | denied, no manager |
| 14 | Anonymous duplex WS | `test_ws_duplex_anonymous_never_constructs_session` | denied, factory not called |
| 15 | Auth once per stream | `test_stream_tts_auth_is_checked_once`; abort behavior is manual | one lookup; generator closes on disconnect |
| 16 | DB missing | `test_missing_database_fails_closed_with_503` | 503, retried next request |
| 17 | DB replaced | `test_replaced_database_is_reopened` | new tokens apply |
| 18 | Warn mode | `test_warn_mode_allows_anonymous_and_logs_missing` | 200/400 path + `auth=missing` |
| 19 | Rate limit | **Deferred by the spec** | not implemented |
| 20 | Oversized inputs | `test_oversized_transcribe_upload_is_413_before_stt`, `test_oversized_synth_text_is_422_before_engine` | 413 / 422 before model |
| 21 | Multi-device | `test_revoked_device_is_rejected_but_other_device_still_works`; CLI test | revoke A -> A 401, B 200 |

- [ ] **Step 5: Confirm the acceptance checklist**

- [ ] Anonymous HTTP voice routes -> 401; valid bearer/cookie -> 200; revoked -> 401.
- [ ] Anonymous WS denied before `accept()`; valid subprotocol -> 101 and streaming works.
- [ ] `warn` allows and logs; `enforce` blocks.
- [ ] Missing DB -> 503, not 200.
- [ ] No token in logs, query strings, or cache headers.
- [ ] `GET /health` remains public.
- [ ] Mic button, hands-free, chat auto-speak, WAV fallback, and the duplex client path validated.
- [ ] `private` cache on synthesized audio; `no-store` on transcribe.
- [ ] Latency: p50 < 0.5 ms / p99 < 2 ms in production; CI guards at 5 ms / 50 ms.

- [ ] **Step 6: Commit any test-only additions**

```bash
git add apps/orchestrator/tests/test_device_lookup.py \
        apps/orchestrator/tests/test_voice_auth.py \
        apps/orchestrator/tests/test_voice_ws_auth.py
git commit -m "test(voice): cover the auth matrix and latency budget"
```

---

## Self-Review Notes

- **Spec coverage:** Track B architecture (Tasks 1-5), client changes (Task 7), CLI/CORS/cache/caps/DB mode/health (Tasks 3, 4, 6, 8), rollout (Task 8), acceptance (Task 9). Deferred items are listed in Global Constraints and explicitly not tasked.
- **Token/type consistency:** `DeviceIdentity(user_id, device_id)`; `resolve_device`; `ReadOnlyDeviceLookup.resolve`; `require_voice_http_device` / `require_voice_ws_device`; `create_voice_app(settings=None)`; `VOICE_WS_SUBPROTOCOL` on both sides; `VOICE_AUTH_REQUIRED_MESSAGE` in every client path.
- **Proportion:** Bodies are given only where the signature and tests do not determine them (SQLite URI construction, subprotocol parsing, the stream 401 short-circuit).
