# Residual Hardening — Design

**Date:** 2026-11-19
**Status:** Approved direction; flash remains a separate physical gate.
**Scope:** the three Release 5 residuals: physical LED firmware, voice endpoint auth, and
WebView renderer memory hardening.

## 1. Intent

Close the remaining gaps without destabilizing the validated Release 5 build:

1. Make the robot's onboard LED controllable by speaking Potaeto Protocol v1, while preserving
   the currently deployed sensors, actuators, BLE behavior, watchdog, and 4 Hz telemetry.
2. Put the standalone voice worker behind the same device authentication as the rest of the core,
   with a safe rollout for already-installed clients.
3. Reduce the WebView renderer's peak and steady-state memory with measurable, JS-only changes,
   and correct the QA evidence that measured only the host process.

The public mirror stays paused. Nothing is published by this work.

## 2. Goals and non-goals

### Goals

- A Potaeto-compatible firmware image for the deployed robot that ACKs `ping` and `led` and
  preserves the existing v2 feature set.
- A reproducible build, verified readback/backup, and a rollback artifact before any flash.
- Device-token authentication on every voice HTTP and WebSocket route, including the worker.
- A `warn` to `enforce` rollout that cannot strand an old APK.
- A measurable renderer-memory benchmark and the P0 fixes that target verified mechanisms.
- Tests, a plan, a deploy, and a device validation pass for each track.

### Non-goals

- Replacing the deployed v2 firmware behavior with `table_robot_v3` in this cycle.
- Losing temperature/humidity, magnetometer, PIR, display, servo, watchdog, or 4 Hz telemetry.
- Reworking chat history virtualization or graph instancing in this cycle (P1, after a baseline).
- Native `onTrimMemory` work (P2; remains deferred).
- Publishing to the public mirror.

Native `onRenderProcessGone` recovery is now **in scope** after the baseline reproduced eight app
deaths. It uses Wry's class-extension hook, `Activity.recreate()`, background deferral, a
two-attempt rate limit, and a native fallback. A controlled renderer recovery is accepted as the
hard guarantee; the renderer itself may still be reclaimed by the OS.

### Anti-goals

- Flashing an unverified image, or flashing without a readback proving the current app image and a
  tested restore path.
- Reporting "OOM fixed" from one surviving run or from host-only memory numbers.
- Enforcing voice auth before the bundled APK and static UI both send credentials.
- Optimistically showing an LED color that the firmware did not ACK.

## 3. Track A — Compatibility firmware (LED)

### Why this path

The deployed firmware is the Legacy `table_robot_v2` sketch. It has no serial input path, so it
cannot parse or ACK Potaeto commands. `table_robot_v3` is not a drop-in replacement: it does not
compile with the installed toolchain, reads the Rev1 HTS221 instead of the Rev2 HS3003, changes the
actuator pin map, drops telemetry fields and the watchdog/PIR/display, and halves the telemetry rate.

A compatibility sketch is the smallest safe change: keep v2's sensor/actuator/BLE/watchdog code and
add only the Protocol v1 command surface.

### Deliverable

New sketch: `firmware/table_robot_v2_potaeto/`.

- Base: the deployed v2 sketch, copied verbatim, with a README stating provenance and the exact
  upstream commit/artifact hash.
- Serial command reader in the main loop: line-buffered, non-blocking, bounded (e.g. 512 bytes),
  newline-delimited JSON.
- Protocol v1 subset:
  - `ping` -> `{"id":..., "v":1, "ok":true, "result":"pong"}`.
  - `led` -> apply raw active-low `r/g/b` and `pattern` (`solid`, `breathe`, `blink`), then ACK with
    the applied values.
  - Unknown command -> `{"id":..., "v":1, "ok":false, "error":"Unknown command: ..."}`.
- LED behavior:
  - Use the existing onboard RGB pins (22/23/24), active-low. The core already inverts software
    0..255 brightness; the firmware accepts the wire values.
  - A serial `ping` or `led` command counts as activity: it wakes the board from `SLEEPING` and
    resets `lastActivityTime`, matching the BLE command path.
  - Add a manual-LED hold so `updateStatusLED()`, `enterSleep()`, and error-state writes do not
    overwrite a commanded color. The hold is 5 minutes, refreshed only by a new serial command (not
    by the core's one-shot handshake ping). While the hold is active the board stays awake; after it
    expires, normal status and sleep behavior resume.
  - Patterns are implemented in the main loop without blocking delays.
- Preserve telemetry exactly as v2 emits it (including `t`, `state`, `conf`, `imu`, `snd`, `prox`,
  `gest`, color, accel/gyro/mag, `tempC`, `hum`, `pressHpa`, `err`), at 4 Hz.
- Preserve BLE, watchdog, sleep, PIR, display, and servo behavior. The BLE command path is not
  replaced by the serial protocol.
- Add a compile-time or runtime protocol version marker so the core's handshake records `v:1`.

Build dependency: `Arduino_JSON` (not currently installed on the build workstation) unless the
implementation uses a small, tested field extractor instead. The plan must choose one and document
it. `Arduino_HS300x` is already installed and must remain the sensor library.

Tooling scope (approved as part of this cycle):
- Install `Arduino_JSON` on the build workstation only.
- Build the artifact on the build workstation.
- Copy the standalone, hash-recorded `bossac` binary and the built app image to the private host so
  the readback/flash can use the board's existing USB connection. Do not install a full toolchain on
  the host.
- Readback is read-only on the board and may run before the flash gate. The flash write remains the
  separate explicit approval.
- If the readback does not match the known v2 image, stop and ask before any write; do not proceed
  with a best-effort restore.

### Build, backup, and flash gate

1. Compile in a temp build path with the existing `arduino:mbed_nano:nano33ble` core.
2. Record artifact size and SHA-256; keep the `.elf` and `.bin`.
3. Read back the deployed app region and compare with the known v2 image hash. If it does not match,
   stop and ask; do not treat restore as proven.
4. Stop the core service before flashing so it cannot hold the serial port.
5. **Hard gate:** the owner must explicitly approve the flash after seeing the artifact hash,
   readback result, rollback artifact, and physical verification plan.
6. Flash app-only; never write the `with_bootloader` image.
7. Verify: bootloader/app enumeration, `ping` ACK with `v:1`, `led` red/green/off ACK, physical LED
   observation, telemetry field set and 4 Hz rate, BLE/actuator/PIR regression.
8. Rollback: flash the verified v2 app image, verify telemetry and no duplicate BLE rows.

### Acceptance

- Compiles reproducibly; artifact hashes recorded.
- Readback proves the deployed image before any write.
- After flash: `ping` 200/ACK, `led` `acked:true`, LED physically changes red -> green -> off.
- A command issued while the board reports `SLEEPING` wakes it and lights the LED.
- The commanded color survives at least 30 seconds of idle and is not blanked by status updates.
- After the 5-minute hold, normal status/sleep behavior resumes without a reboot.
- Telemetry retains `tempC`, `hum`, `mx/my/mz`, `acc`, `conf`, `err`, and 4 Hz cadence.
- No actuator, display, PIR, BLE, or watchdog regression observed.
- The app shows the confirmed color only after the ACK.

## 4. Track B — Voice endpoint authentication

### Architecture

Use the existing 30-day device bearer token. The voice worker validates it against a read-only
connection to the shared SQLite database; no new secret, token type, or network hop.

- Shared helper: `hash_token(token)` -> `SELECT id, user_id, revoked_at FROM devices WHERE
  token_hash = ?`, uniform 401 for missing/unknown/revoked.
- Credential order: `Authorization: Bearer` -> `potaeto_device` cookie -> WebSocket subprotocol.
- HTTP routes: `synthesize`, `transcribe`, `stream/tts`.
- WebSocket routes: `stream/tts`, `stream/stt`, `duplex`; token in
  `Sec-WebSocket-Protocol: potaeto.v1, <token>`, authenticated before `accept()`. Never query-string
  tokens.
- DB access: per-request read-only connection (`mode=ro`, `query_only=ON`, `busy_timeout`), reopen on
  inode change, fail closed with 503 if unavailable. The worker never runs migrations.
- Modes: `POTAETO_VOICE_AUTH=warn|enforce`; `warn` logs presence/validity only, `enforce` rejects.
  Production flips to `enforce` only after the new APK and static UI are validated.
- App factory: `create_voice_app(settings=None)` so tests can inject a temp DB.

### Client changes

- `VoiceInputButton.tsx`, `VoiceAmbientOrb.tsx`: add bearer + `credentials: 'include'`.
- `streaming-speech.ts`, `speech.ts`, `hands-free-controller.ts`: add `credentials: 'include'`;
  surface 401 as a re-pair message, never silently fall back to device TTS.
- `duplex-client.ts`: replace `?token=` with the subprotocol; update its URL test.
- `streaming-stt.ts`, `gapless-audio.ts`: add the subprotocol helper before they are wired.
- Centralize token extraction and subprotocol construction in one helper.

### Supporting hardening (same track, scoped)

- Add `devices` / `revoke-device` CLI so revocation is operable.
- Tighten worker CORS from reflect-any-origin to configured origins plus the Tauri origins.
- `Cache-Control: private` for synthesized audio; no cache on 401/503 or transcribe.
- Add a transcribe upload cap and a synth text cap; reject before model work.
- Change `potaeto.db*` to group/user-readable only (0600/0640) during deployment.
- Keep `/health` public.
- Explicitly deferred to a follow-up hardening plan: `UNIQUE INDEX devices(token_hash)` migration,
  worker systemd sandboxing (`ProtectSystem`, `PrivateTmp`, `ReadOnlyPaths`, `NoNewPrivileges`), and
  rate limiting. The worker's per-request table scan is acceptable at the current device count; the
  index is not required for auth correctness and would add a live migration to this cycle.

### Decisions from plan review

- Code default stays `warn` when `POTAETO_VOICE_AUTH` is unset for this release. Production sets
  `warn`, validates the new APK/static UI, then flips the environment to `enforce`. A later release
  may make `enforce` the code default.
- Transcribe upload cap is **16 MiB**; synth text cap is 4000 characters.
- Synthesized audio is `Cache-Control: private, max-age=86400`; 401/503 and transcribe responses are
  not cacheable.
- An already-open WebSocket stays authenticated until it closes; a lifetime cap is deferred.
- Core CORS tightening is out of scope for this cycle; only the voice worker is tightened.
- The duplex client is not UI-wired; its evidence is the authenticated 101 probe plus pytest/WS
  tests, not a phone path.
- The warn window is gated on validation, not a fixed 24–48 hours.

### Acceptance

- Anonymous HTTP voice routes -> 401; valid bearer/cookie -> 200; revoked -> 401.
- Anonymous WebSocket handshake denied before `accept()`; valid subprotocol -> 101 and working
  stream.
- `warn` mode allows but logs; `enforce` blocks.
- DB missing -> 503, not 200.
- No token appears in logs, query strings, or cache headers.
- Mic button, hands-free, chat auto-speak, WAV fallback, and duplex test client all validated.

## 5. Track C — Renderer memory hardening (P0)

### What the evidence actually says

The prior `dumpsys meminfo <package>` numbers were host-process-only. The renderer is a separate
sandboxed process and was not sampled. `largeHeap` cannot raise the renderer budget. Wry 0.57.2 does
not implement `onRenderProcessGone`, so an unhandled renderer kill takes the app process with it.

### P0 deliverables (JS only)

1. **Visibility and picker lifecycle**
   - `useAppVisibility()` on `visibilitychange` + `pagehide`.
   - Stop the camera, null `video.srcObject`, pause the dHash interval, and release the preview URL
     before opening the picker and on hide.
   - Pause mascot and graph rAF on hide; resume only when visible.
   - `track.onended`/`onmute` updates the "LIVE" state truthfully.
2. **Bounded preview**
   - Generate a 320 px thumbnail via `createImageBitmap(file, {resizeWidth: 320,
     resizeQuality: 'low'})` -> canvas -> JPEG quality 0.6, capped at ~40 KB.
   - If resize is unavailable, show a filename/size tile rather than decoding the full image.
   - Keep the `File` for analysis; free the preview before analyze.
3. **Gaze loop**
   - Skip state updates below ~0.01 movement; throttle to ~15 fps; stop the rAF while hidden.
4. **HUD blur**
   - Remove mobile `backdrop-blur` from the root/header/badges; keep it behind `sm:` where safe.
5. **Crash breadcrumb**
   - Move the upload-pending marker to `localStorage` with a timestamp and 10-minute expiry.
   - Clear on successful analysis or explicit cancel.
   - Persist only the current composer text, keyed per conversation, with the same timestamp and
     10-minute expiry. Restore it on mount, clear it on send, and do not add multiple drafts,
     prompt-editing restoration, or an explicit-close prompt. This is a small keyed helper, not a
     draft-management feature.
6. **Observability**
   - `[POTAETO_MEM]` console markers for visibility, camera start/stop, preview decode, analyze,
     WebGL create/dispose, trim, rendered message count, and graph node count.
   - `scripts/qa-webview-mem.sh` sampling host **and renderer** PMF, plus the existing logcat
     markers.
   - Correct the Release 5 QA report's memory section to say host-only and cite the new protocol.

### Deferred (P1/P2)

- Chat history windowing (needed before a long-session pass).
- Graph instancing and layout off the first paint.
- Mascot DPR/MSAA reduction and dynamic code splitting.
- Native `onTrimMemory` bridge. Renderer-death recovery is implemented separately via Wry's class
  extension (`RendererRecovery.kt` + `.cargo/config.toml`).

### Acceptance

Numeric caps are fixed before measurement and are not relaxed to make a run pass:

```
CAP_RENDERER = min(300 MB, 0.05 x MemTotal)
CAP_TOTAL    = min(650 MB, 0.11 x MemTotal)   # host PMF + renderer PMF
idle creep   <= +25 MB and <= 1.10x the pre-phase value, 60 s after each phase
cross-run    cold-start baseline within +/-25 MB of run 1; slope < 5 MB/run
```

- Run one **pre-change baseline** on the current build, with host and renderer PMF, before applying
  the P0 fixes. This is the first renderer measurement, not a claim of reduction.
- After the fixes, run the protocol twice on the real device; if a 2 GB AVD is already available,
  add one emulator run. If no AVD is available, record that explicitly rather than skipping it
  silently.
- P0 unit/component tests pass.
- Each post-fix run covers picker x10, 48 MP x5, background x10, 300-message chat, graph, and 15 min
  endurance; reports host and renderer PIDs/PMF; shows no **app-process** kill, no tile exhaustion,
  and no creep beyond the caps. If the OS reclaims a renderer, the run must show
  `POTAETO_RENDERER_GONE`, a controlled recreate, the same host PID, and the draft preserved;
  an uncontrolled kill is a failure.
- `chrome://crash` and `chrome://kill` both recover in place; the loop guard stops after two
  automatic attempts and shows the native fallback. Fallback **Restart** is a user-initiated,
  in-process `recreate()` (never a process kill or background Activity launch), resets the loop
  counter, and must return with the same host PID; **Close** dismisses the dialog without retrying.
- The 300-message long-session phase is recorded as a known gap until P1 history windowing; it is
  not used to claim a pass.
- The QA report states host-only vs renderer memory correctly.

## 6. Execution order

1. Design review (builder check).
2. Plans per track.
3. Parallel worktrees:
   - `feat/r5-led-compat` — firmware sketch, build/readback tooling, docs.
   - `feat/r5-voice-auth` — backend, clients, tests.
   - `feat/r5-oom-p0` — frontend, hook, preview, gaze, markers, sampler.
4. Local gate per track; merge into a hardening branch.
5. Deploy voice auth in `warn`, build/install the APK, validate.
6. Flip to `enforce`, validate 401/200 and all voice surfaces.
7. Deploy OOM P0, run the memory protocol twice.
8. Prepare the firmware artifact/readback, then **stop** for the physical flash approval.
9. Post-flash HIL validation and LED physical observation.
10. Update the QA/closeout report; private `main` only; public mirror paused.

## 7. Calls made (not owner decisions)

- Compatibility firmware over v3 for this cycle.
- Serial `ping`/`led` counts as activity; the manual hold suppresses status/sleep writes and keeps
  the board awake for 5 minutes, then normal behavior resumes.
- Copying the verified `bossac` binary and app image to the private host is approved tooling;
  flashing still requires the separate explicit approval.
- Existing device token + worker DB validation + WS subprotocol.
- `warn` then `enforce`, not immediate enforcement; the flip is gated on the new APK/static UI
  validation, not a fixed 24–48 hour window.
- Transcribe cap 16 MiB, synth text cap 4000 characters, private audio cache.
- P0-only OOM this cycle; P1 after a measured baseline. One pre-change baseline plus two post-fix
  real-device runs; 2 GB AVD only if already available (none is installed here).
- Numeric memory caps from the research are normative and fixed before measurement.
- Voice-auth scope includes CLI revocation, CORS/cache/caps, and DB file mode; index migration,
  systemd sandboxing, rate limiting, and core CORS tightening are deferred.
- Chat draft means only the current composer text per conversation, 10-minute expiry, restore on
  mount, clear on send.
- 320 px thumbnail preview; no full-resolution preview on phones.
- No native Wry changes in this cycle.

## 8. Risks

| Risk | Mitigation |
|---|---|
| Compat firmware breaks a v2 feature | Copy v2 verbatim; additive protocol code; readback/rollback; post-flash field/actuator checks |
| Flash bricks the board | App-only write, bootloader untouched, verified backup, stop core, abort on bootloader mismatch |
| Voice auth strands an old APK | `warn` window, client fixes first, enforce only after device validation |
| Worker DB read failure | Fail closed 503, reopen on inode change, no positive auth cache |
| OOM still kills under sustained pressure | Report honestly; P1/P2 documented; measurement protocol instead of one-run claims |
| Memory fixes regress UI | Component tests, phone sanity, feature-flag-free but reversible commits |

## 9. Privacy

This design and its plans use neutral host/device references. No credentials, tokens, chat content,
memory content, camera imagery, or personal data are included. The private memory store is not
copied into the repository.
