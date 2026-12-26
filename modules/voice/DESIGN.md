# Voice — Design

## Purpose

Voice provides speech input and output for Potaeto: HTTP synthesis and
transcription, streaming PCM endpoints, full-duplex conversational audio, and
the standalone `potaeto-voice` worker that Caddy proxies behind `/v1/voice/*`.
It owns no database tables; its only persistent state is the audio cache on
disk and device-token lookups against the kernel `devices` table.

## Architecture

```
Chat UI / journal (frontend libs)
        │  HTTP + WS, device credential
        ▼
Caddy /v1/voice/* ──> potaeto-voice worker (port 8012, app.modules.voice.server)
                           │  router: app/modules/voice/api.py
                           ├─ TTS engines: Kokoro, SuperTonic, Piper
                           ├─ STT: Whisper CLI, streaming Sherpa/fallback
                           └─ DuplexSession + turn-taking
```

- In the core process, `module.py` mounts the same router under `/v1/voice`.
  In deployment, `deploy/potaeto-voice.service` runs
  `uvicorn app.modules.voice.server:app --port 8012`; `deploy/Caddyfile`
  forwards `/v1/voice/*` to `127.0.0.1:8012` so core never sees these requests.
- `server.create_voice_app(settings)` builds a FastAPI app with exact CORS
  origins from `settings.cors_origins`, exposes engine/audio headers, logs the
  TTS engine report, and pre-warms Kokoro in startup (failures are logged, not
  fatal). It rejects an in-memory `POTAETO_DB_PATH`.
- `api.py` lazily creates process-wide engine managers (`_tts`, `_kokoro_tts`,
  `_supertonic_tts`, `_parallel_managers`, `_stt`, streaming managers) selected
  by env-configured model paths and cache dir.
- `src/modules/voice/lib/` holds the browser clients; the chat shell components
  and journal consume them. The public barrel exports transcription and the
  hands-free controller used by journal.

## Engines and sidecars

- **Kokoro-82M** (`kokoro_tts.py`) — 24 kHz ONNX synthesis, voice presets and
  blend formulas (`0.65 * af_bella + 0.35 * af_heart` default), SHA-256 disk
  cache, idle unload, fallback tone when the model is unavailable, optional
  Ogg/Opus encoding through `ffmpeg` when the client accepts it.
- **SuperTonic 3** (`supertonic_tts.py`) — 24 kHz flow-matching ONNX engine
  with 2-step fast / 5-step quality modes and style JSON support.
- **Piper** (`tts.py`) — 22.05 kHz CLI synthesis using
  `POTAETO_PIPER_MODEL`; writes a silent fallback WAV when the binary/model is
  missing.
- **Whisper** (`stt.py`) — `whisper-cli` transcription; transcodes input to
  16 kHz mono WAV with `ffmpeg` or a pure-Python fallback; honors
  `POTAETO_WHISPER_TIMEOUT_S` (default 300 s) and `POTAETO_WHISPER_THREADS`.
- **Streaming** (`streaming_tts.py`, `streaming_stt.py`, `parallel_tts.py`) —
  clause-priority splitting capped at 18 words per synthesis unit, parallel
  sentence requests, and a Sherpa streaming STT session with Whisper fallback.
- **Duplex** (`duplex.py`) — `TurnTakingController` state machine (`IDLE`,
  `USER_TALKING`, `PO_TALKING`, `DUAL_TALK`) classifying overlap as
  backchannel (short tokens/under 350 ms) vs barge-in, `TruncatedContextLedger`
  for interruption-safe context, and `DuplexSession` coordinating PCM input,
  STT, and TTS over one WebSocket.

Engine selection for `/synthesize` and `/stream/tts`: explicit `engine`,
otherwise Piper when an `en_US-...`/`lessac` voice is supplied, otherwise
`POTAETO_DEFAULT_TTS_ENGINE`, otherwise Kokoro. Report headers must reflect
the engine that actually produced audio (including `fallback`), never claim a
model that produced a synthetic tone.

## Auth and security contract

- `app/auth/voice.py` provides `require_voice_http_device`,
  `require_voice_ws_device`, and `accept_voice_websocket`.
- HTTP credential order: `Authorization: Bearer <token>` then the
  `potaeto_device` cookie. A present but malformed `Authorization` header is a
  client error and does not fall through to the cookie.
- WebSocket credential order: bearer header, cookie, then
  `Sec-WebSocket-Protocol: potaeto.v1, <token>`. Sockets are authenticated
  before `accept()`, and the server selects `potaeto.v1` when offered.
- Tokens are never read from query strings and never logged; log lines contain
  only `auth=<missing|invalid|ok> mode=<warn|enforce> transport=<http|ws>`.
- `POTAETO_VOICE_AUTH`: config default is `warn`; only the exact value `warn`
  observes and allows, anything else (including typos/empty) enforces.
- The worker's `ReadOnlyDeviceLookup` opens a fresh SQLite connection per
  request using a proper `file:` URI with `mode=ro`, `PRAGMA query_only=ON`,
  and `busy_timeout=2000`. Missing/unreadable DB raises
  `VoiceAuthUnavailable` → 503 with `Retry-After: 5`. A replaced DB file is
  observed on the next request (no positive auth cache).

## API contract summary

- `POST /v1/voice/synthesize` — body `SynthesizeRequest` (`text` 1–4,000,
  optional `voice`, `engine`, `steps`, `speed`, `parallel`). Returns audio with
  cache/timing/engine/audio-format headers and `ETag`; chooses WAV by default
  or Ogg/Opus if `Accept` allows and encoding succeeds (`X-TTS-Wire`).
- `POST /v1/voice/transcribe` — multipart `file` or `audio`, capped by
  `settings.voice_max_upload_bytes`; returns `{"text": "..."}`.
- `POST /v1/voice/stream/tts` — returns `StreamingResponse` of raw PCM chunks
  (`audio/pcm`, `s16le`, mono) with setup timing and engine headers.
- `WS /v1/voice/stream/stt` — accepts binary PCM chunks; text JSON `flush`,
  `eof`, `reset` (replies with events and `reset_ack`). Errors send
  `{"type": "error", ...}`.
- `WS /v1/voice/stream/tts` — JSON `prompt`/`text`/`flush`/`barge_in`; emits
  `sentence_start`, binary PCM chunks, `sentence_end`, `done`, `interrupted`.
- `WS /v1/voice/duplex` — bidirectional PCM/JSON protocol handled by
  `DuplexSession.run`.
- `GET /health` — public worker health (`{"status": "ok", "service":
  "potaeto-voice"}`).

## Feature flags and environment

- `POTAETO_VOICE_AUTH` (default `warn`, enforce otherwise),
  `POTAETO_VOICE_MAX_UPLOAD_BYTES` (default 16 MiB).
- Model/cache: `POTAETO_KOKORO_MODEL`, `POTAETO_KOKORO_VOICES`,
  `POTAETO_SUPERTONIC_MODEL`, `POTAETO_PIPER_MODEL`,
  `POTAETO_WHISPER_MODEL`, `POTAETO_AUDIO_CACHE_DIR`,
  `POTAETO_DEFAULT_TTS_ENGINE`.
- STT child-process bounds: `POTAETO_WHISPER_TIMEOUT_S`,
  `POTAETO_WHISPER_THREADS`.
- CORS origins and cookie settings come from core `Settings`
  (`POTAETO_CORS_ORIGINS`, `POTAETO_COOKIE_SECURE`); no extra auth service hop
  or new token type exists.

## Dependencies and historical notes

- Backend/frontend module dependencies: none (`depends_on = []`,
  `frontend_depends_on = []`). Kernel files used: `app/auth/voice.py`,
  `app/auth/device_lookup.py`, `app/config.py`, `app/logging_setup.py`.
- Consumed by journal frontend (public barrel), shell chat components, and
  wearables audio notes (backend `WhisperStt`/`get_stt` through the module
  root).
- Dated plans in `docs/` predate the module move (`app/api/voice.py`,
  `app/voice/*`, `src/lib/voice/*`); current code lives under
  `apps/orchestrator/app/modules/voice/` and `src/modules/voice/`. The auth
  plan's `warn`/`enforce` rollout and no-query-token rules remain the contract.
