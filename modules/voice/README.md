# Voice

Local and remote speech synthesis/transcription for Potaeto: Kokoro-82M,
SuperTonic 3, and Piper TTS; Whisper STT; streaming STT/TTS WebSockets; a
full-duplex conversational session; and the standalone `potaeto-voice` worker.
The module owns the voice engines, HTTP/WebSocket routes, voice credential
checks, and frontend voice clients (transcription, speech, streaming, duplex,
hands-free capture).

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/voice/` |
| Backend tests | `apps/orchestrator/tests/test_voice*.py`, `test_duplex_voice.py`, `test_kokoro_tts.py`, `test_parallel_tts.py`, `test_streaming_voice.py`, `test_supertonic_tts.py` |
| Frontend | `src/modules/voice/` (`lib/`, `index.ts`) |
| Frontend public entry | `src/modules/voice/index.ts` |
| Deploy | `deploy/potaeto-voice.service` |
| Docs | `modules/voice/` |

Chat UI components live in the shell (`src/components/chat/`, chat route) and
consume the module's client libraries; journal consumes the public barrel.

## Backend API

Public root `app/modules/voice/__init__.py` exports the engines/managers
(`PiperTts`, `KokoroTts`, `SuperTonicTts`, `WhisperStt`, streaming managers,
`DuplexSession`, `TurnTakingController`, `TruncatedContextLedger`,
`get_stt`, helpers). `module.py` mounts the `/v1/voice` router; no tools or
lifecycle hooks are registered in the core process.

The router is also mounted by the standalone worker app
(`app.modules.voice.server:app`, port `8012`, proxied by Caddy from
`/v1/voice/*`). Endpoints:

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/voice/synthesize` | Synthesize WAV (or Ogg/Opus when accepted) with caching and headers |
| `POST` | `/v1/voice/transcribe` | Upload audio (`file` or `audio`) and return `{text}` |
| `POST` | `/v1/voice/stream/tts` | Stream raw mono `s16le` PCM (`audio/pcm`) at the engine's sample rate |
| `WS` | `/v1/voice/stream/stt` | 16 kHz 16-bit mono PCM chunks; text `flush`/`eof`/`reset` |
| `WS` | `/v1/voice/stream/tts` | Sentence streaming with `prompt`/`text`/`flush`/`barge_in`; JSON + binary PCM |
| `WS` | `/v1/voice/duplex` | Full-duplex conversation session (PCM in, STT, TTS, turn-taking) |
| `GET` | `/health` | Worker health (public, worker app only) |

Synthesis requests cap text at 4,000 chars (`MAX_SYNTH_TEXT_CHARS`), accept
`engine` (`kokoro`, `supertonic`, `piper`), optional `voice` (preset or blend
formula), `steps`, `speed`, and `parallel`. Responses advertise
`X-TTS-Engine`, `X-TTS-Cache`, `X-TTS-Words`, `X-TTS-Model-Loaded`,
`X-TTS-Wire`, `X-Audio-Rate`, `X-Audio-Channels`, `X-Audio-Format`,
`Server-Timing`, and `ETag`; `/synthesize` sets `Cache-Control: private,
max-age=86400`, `/stream/tts` sets `private`, `/transcribe` sets `no-store`.
Uploads are capped by `POTAETO_VOICE_MAX_UPLOAD_BYTES` (default 16 MiB) and
reject oversize bodies with 413.

## Authentication

`app/auth/voice.py` (kernel) protects every voice HTTP and WS route. Credential
order is `Authorization: Bearer` → `potaeto_device` cookie → WebSocket
subprotocol `potaeto.v1, <token>`. Tokens are never accepted from query
strings. `POTAETO_VOICE_AUTH` defaults to `warn` (logs `auth=... mode=...` and
allows); any non-`warn` value enforces and rejects with 401. The standalone
worker validates tokens through a fresh read-only SQLite lookup per request
and fails closed with 503 `Retry-After: 5` if the database cannot be read.

## Frontend clients

`src/modules/voice/index.ts` exports `postVoiceTranscribe`,
`HandsFreeVoiceController` (plus thresholds, `pcmToWav`, `resampleTo16k`, and
types). The full client library under `src/modules/voice/lib/` also contains:

- `auth.ts` — device token loading, bearer headers, `potaeto.v1` subprotocol
  offering, WS URL conversion, `VoiceAuthError`, and re-pair messaging.
- `transcribe.ts` — authenticated multipart upload to `/v1/voice/transcribe`.
- `speech.ts` — multi-tier speech player (Web Speech API → server WAV) with
  text cleanup and sentence splitting (18-word synthesis cap).
- `streaming-speech.ts` — sentence-streamed `/v1/voice/stream/tts` playback via
  `GaplessAudioPlayer`, with WAV fallback except on auth failure.
- `streaming-stt.ts`, `duplex-client.ts`, `gapless-audio.ts` — live microphone
  streaming, duplex turn state, and gapless Web Audio queues.
- `hands-free-controller.ts` — RMS-based speech commit, echo guard, and
  sustained barge-in for hands-free chat.

## Tests and commands

```bash
python3 scripts/modules.py test voice
python3 scripts/modules.py test voice --backend
python3 scripts/modules.py test voice --frontend

(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_voice*.py tests/test_duplex_voice.py tests/test_kokoro_tts.py tests/test_parallel_tts.py tests/test_streaming_voice.py tests/test_supertonic_tts.py)
npx vitest run src/modules/voice
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, engines, routes, auth, deployment.
- [PATTERNS.md](PATTERNS.md) — auth, audio, caching, security, testing rules.
- [AGENTS.md](AGENTS.md) — working rules and recipes for agents.
- [docs/voice-auth-plan.md](docs/voice-auth-plan.md) — endpoint auth rollout.
- [docs/release-5-kokoro-plan.md](docs/release-5-kokoro-plan.md) — Kokoro
  latency plan.
- [docs/benchmarks/tts-before.json](docs/benchmarks/tts-before.json) and
  [docs/benchmarks/tts-after.json](docs/benchmarks/tts-after.json) — TTS
  latency measurements.
- [Repository architecture](../../docs/ARCHITECTURE.md) and
  [shared patterns](../../docs/PATTERNS.md).

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
