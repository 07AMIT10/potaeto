# Voice — Agent Guide

## Read order

1. Root `AGENTS.md`.
2. `docs/ARCHITECTURE.md` and `docs/PATTERNS.md`.
3. `modules/voice/README.md`, then `DESIGN.md` and `PATTERNS.md`.
4. Code: `apps/orchestrator/app/modules/voice/` (`module.py`, `api.py`,
   `server.py`, engine modules), kernel auth (`app/auth/voice.py`,
   `app/auth/device_lookup.py`), `src/modules/voice/lib/`, and
   `deploy/potaeto-voice.service`.

## Owned paths

- Backend: `apps/orchestrator/app/modules/voice/`
- Backend tests: the `backend_tests` globs in `modules/voice/module.toml`
  (`test_voice*.py`, `test_duplex_voice.py`, `test_kokoro_tts.py`,
  `test_parallel_tts.py`, `test_streaming_voice.py`,
  `test_supertonic_tts.py`)
- Frontend: `src/modules/voice/` (public entry `index.ts`)
- Deploy: `deploy/potaeto-voice.service`
- Docs: `modules/voice/` (`module.toml`, four docs, `docs/`)

Kernel files `app/auth/voice.py` and `app/auth/device_lookup.py` implement the
auth contract this module relies on; they are outside module paths, so
coordinate before editing them.

## Declared dependencies

From `modules/voice/module.toml`:

```toml
depends_on = []
frontend_depends_on = []
```

No module dependencies. Other modules consume Voice: `journal` frontend
(`postVoiceTranscribe`, hands-free controller via `src/modules/voice/index.ts`)
and `wearables` backend (`WhisperStt`/`get_stt` via `app.modules.voice`), so
keep the public roots stable.

## Common tasks

- **Change a voice route or payload:** update `api.py` models/handlers, the
  matching client in `src/modules/voice/lib/`, tests on both sides, and the
  README/DESIGN endpoint/header tables. Every new HTTP/WS route must use
  `require_voice_http_device`/`require_voice_ws_device` and call
  `accept_voice_websocket`.
- **Add or tune an engine:** keep lazy singleton accessors in `api.py`,
  env-driven model paths, cache keys including engine+voice+speed+steps, and
  honest `X-TTS-Engine` labels. Add unit tests with mocked models/subprocesses;
  never require real model binaries.
- **Change streaming behavior:** keep WAV fallback intact, update
  `streaming_tts.py`/`parallel_tts.py` and the client `speech.ts`/`streaming-speech.ts`
  splitter together, and preserve barge-in cancellation.
- **Touch auth:** update `POTAETO_VOICE_AUTH` semantics only in kernel
  `app/auth/voice.py` tests; verify warn/enforce, WS subprotocol, no query
  tokens, and worker read-only DB failure cases.
- **Update docs/benchmarks:** keep `docs/benchmarks/tts-*.json` as recorded
  measurements; new plans go under `modules/voice/docs/` with neutral paths.

## What not to touch

- Do not add routes to `app/main.py`, tools to `app/agent/factory.py`, or auth
  logic to shell components. Chat components belong to the shell
  (`src/components/chat/`), not `src/modules/voice/`.
- Do not accept query-string tokens, log secrets/text, add a positive auth
  cache in the worker, or return cache headers on 401/503. Do not deep-import
  `src/modules/voice/lib/*` from another module (use `index.ts`) or hand-edit
  generated catalog files.

## Commands and definition of done

```bash
python3 scripts/modules.py test voice
(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_voice*.py tests/test_duplex_voice.py tests/test_kokoro_tts.py tests/test_parallel_tts.py tests/test_streaming_voice.py tests/test_supertonic_tts.py)
npx vitest run src/modules/voice
npx tsc --noEmit
python3 scripts/check_boundaries.py
python3 scripts/modules.py check
bash scripts/check-pii.sh
```

Done means: module backend/frontend tests pass, typecheck is clean, boundary,
catalog, and PII checks pass, auth/privacy invariants above are respected, and
the four module docs reflect any API/flag/deploy changes. For docs-only
changes, skip code tests and formatters.
