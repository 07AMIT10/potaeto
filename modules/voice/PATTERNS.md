# Voice — Patterns

## Auth and privacy rules

- Never accept a token from a query string. HTTP order is bearer header, then
  `potaeto_device` cookie; WS adds `potaeto.v1, <token>` subprotocol. A present
  malformed `Authorization` header must fail without falling back to the cookie.
- Authenticate WebSockets before `accept()`; select `potaeto.v1` when offered.
- Never log tokens, `Authorization` headers, device ids, query strings, or user
  text. Auth logs are exactly `auth=... mode=... transport=...`; TTS engine
  reports log model paths/availability only.
- `POTAETO_VOICE_AUTH` is fail-closed: only exact `warn` observes; anything
  else enforces. Do not weaken unknown values to warn.
- Standalone worker DB lookup has no cache: fresh read-only connection per
  request (URI-encoded `mode=ro`), `query_only=ON`, `busy_timeout=2000`, fail
  closed with 503 + `Retry-After: 5`. Do not add a positive token cache; a
  backup/restore can swap the DB inode.
- Core and worker use shared kernel auth (`app/auth/voice.py`,
  `device_lookup.py`); voice module code must import them through the kernel,
  not duplicate credential parsing.

## Audio and streaming patterns

- Keep the WAV `/synthesize` endpoint working for clients that cannot stream;
  `/stream/tts` returns raw PCM (`audio/pcm`) and relies on clients to buffer.
- Synthesis happens off the event loop (`asyncio.to_thread`) in blocking
  conversions; never call blocking ffmpeg/whisper work directly in an async
  route. Keep `FileResponse` unread for `/synthesize` (return bytes directly,
  tests monkeypatch `FileResponse` to prove it).
- `sanitize_speech_text` strips emoji/visual symbols and markdown; cache keys
  are SHA-256 based on engine, sanitized text, voice, speed, steps. Do not then
  reread cached WAVs from disk on the response path.
- Response headers must be honest: `X-TTS-Engine` reports `fallback` when the
  engine used a synthetic tone; `X-Audio-Rate` reflects the real engine/WAV
  rate; `X-TTS-Cache` reflects actual hit/miss; `Server-Timing` reports
  synthesis duration.
- Pitch/energy/style text must not be inferred; voice blends are parsed with
  `parse_voice_blend` and presets come from `VOICE_PRESETS`/`DEFAULT_VOICE`.
- Cap synthesis units at `MAX_SYNTH_WORDS = 18` in both server and client
  splitters; merge short fragments and split long clauses at the best clause
  boundary so time-to-first-audio stays low.
- Streaming cancellation: `barge_in`/`prompt` cancels the active worker task,
  clears the splitter, and replies `interrupted`; never let stale synthesis
  frames leak into the next turn. Duplex overlap uses
  `TurnTakingController.classify_overlap` (backchannel vs barge-in).
- Uploads are bounded before model work (`read(limit + 1)` → 413); temp files
  are always cleaned up; `/transcribe` responses are `no-store`.

## Frontend patterns

- All voice requests go through `lib/auth.ts` (`voiceRequestInit`,
  `voiceWebSocketProtocols`, `voiceWebSocketUrl`): `credentials: 'include'`,
  bearer when a stored `potaeto_device_token` exists, subprotocol for sockets.
  Do not hand-roll fetch/WebSocket auth or add query tokens.
- A 401 becomes `VoiceAuthError`; callers surface `VOICE_AUTH_REQUIRED_MESSAGE`
  once via `onAuthError` or the `potaeto:voice-auth-required` event. After a
  401, do not silently fall back to device/WAV speech or fallback tone.
- `StreamingSpeechPlayer` keeps at most two sentence requests in flight and
  falls back to `SpeechPlayer` (WAV) only for non-auth stream failures.
- `HandsFreeVoiceController` constants are part of the public barrel used by
  journal live tap; keep threshold names exported and stable.
- Client splitter and server splitter must agree on word cap and cleanup rules
  (`cleanSpeechText` mirrors server sanitization; 18-word cap).
- Chat components live in shell paths (`src/components/chat/`), not in
  `src/modules/voice/`; do not move them into the module without a manifest
  change.

## Testing patterns

- Backend tests cover engines with mocked models/subprocesses and synthetic
  PCM; never require real ONNX models or `ffmpeg`/`whisper-cli` in unit tests.
  Auth tests exercise warn/enforce, malformed header vs valid cookie, WS
  subprotocol selection, read-only DB failure/special-character paths, and
  replaced DB inode. CORS tests assert exact allowed origins and exposed
  headers.
- Frontend tests mock `fetch`/`WebSocket`/Web Audio and clock behavior; cover
  re-pair messaging on 401, no WAV fallback after auth failure, streaming
  fallback on other errors, and barge-in/stop cancellation.
- Use `monkeypatch`/module globals carefully: `api.py` caches engine managers
  process-wide; tests reset them explicitly.

## Pitfalls

- Adding an engine requires updating `resolve_engine`, engine labels,
  cache-key computation, and `X-TTS-*` headers. Keep `/stream/tts` and
  `/synthesize` selecting the matching manager for the requested engine.
- The worker must stay standalone (`create_voice_app`): no core shared DB, only
  `ReadOnlyDeviceLookup`. Keep `/health` public on the worker.
