# Release 5 Hardening — QA and Closeout

**Date:** 2026-11-21
**Validated code:** `release-5-hardening` at `1438220`
**Final APK:** arm64 debug, SHA-256 `c9fa2df4…bd07`
**Public mirror:** paused; private repository only.

## 1. Summary

The hardening cycle closed the real gaps found after Release 5:

- the robot now runs a v2-compatible firmware that ACKs Protocol v1 `ping`/`led` while preserving telemetry, BLE, servos, display, PIR, watchdog, and 4 Hz sampling;
- voice TTS/STT is authenticated at the worker in `enforce` mode, with WebSocket subprotocol credentials and access-log redaction;
- renderer memory is bounded and recoverable: native renderer-death recovery, a short foreground-service keep-alive, a 100-message render window, a 300-node phone graph cap, a 24 MP preview guard, and server-side 48 MP downsampling;
- background agent tasks are real: a bounded `AgentLoop`, filtered read-only tools, tool evidence, markdown artifacts, task history/detail, and honest failures;
- approvals resume the interrupted turn and execute the approved tool; `run_command` works on this host through a documented fallback;
- crons, DAG actions, swarms, memory, voice, vision, and hardware were exercised on the phone rather than assumed.

Two memory protocol runs on the final build pass the fixed caps. The only open functional caveat is external: OpenRouter's free vision model hit its daily quota (`429 free-models-per-day`), so live 48 MP analysis returned 502 during the final memory runs; the transport and memory path were verified, and a 48 MP request returned 200 earlier the same day before the quota was exhausted.

## 2. Local gate

| Check | Result |
|---|---|
| Python tests | **900 passed, 1 skipped** |
| Frontend tests | **619 passed, 66 files** |
| TypeScript | clean |
| Production build / static export | clean, 11 pages |
| Smoke (`sync pull`, chat stream) | passed |
| PII scan | clean (590 files) |
| QA script selftests | **27 passed** (fake adb/curl) |

The QA test suite includes renderer recovery, approval resume/reconciliation, agent task runner/artifacts, vision limits/multipart, task UI, graph disposal/quality, crons, DAG, swarms, and the reusable QA scripts.

## 3. Firmware / LED

The deployed v2-compatible sketch adds only Protocol v1 `ping` and `led` to the Legacy v2 behavior:

- Build: 393,936 B flash / 74,912 B RAM; artifact 393,944 B, SHA-256 `2b705934…`.
- Reproducible build; 565 native assertions and 23 static tests.
- Pre-flash: deployed v2 attested **90/90** 4-KiB CRC chunks (bootloader `R` unsupported; `Z` CRC-16 works).
- Flash: app-only write, built-in verify, landing scan **97/97**, reset, core handshake `protocol_version=1`, no timeout.
- Post-flash: telemetry 3.69 Hz with the full v2 field set; LED red/green/off ACKed; physical red → green → blue → white → off confirmed by the owner.
- The green power LED beside the dim RGB LED explains the earlier “red doesn’t look red” impression; the RGB mapping is correct.
- Robot `express`/`chime` remain unsupported by the compatibility firmware and now fail honestly (`ok:false` + firmware limitation), never as fake success.

## 4. Voice authentication

- Worker validates the existing 30-day device token against a read-only SQLite connection; HTTP bearer/cookie; WebSocket `Sec-WebSocket-Protocol: potaeto.v1, <token>`.
- `POTAETO_VOICE_AUTH=enforce` is live: anonymous HTTP/WS 401, valid token 200/101.
- 21-case auth matrix passed; DB failures fail closed 503; revocation works; transcribe/synth caps (16 MiB / 4000 chars).
- Log redaction replaces `token=`, `access_token`, `api_key`, `secret`, `password`, `key`, `code` query values with `<redacted>`; a live probe confirmed it.
- The voice worker uses a 2 GB cgroup (~900 MB current, 0 swap); Piper is 22.05 kHz; Kokoro streaming remains the perceived-latency path.

## 5. Background tasks and agents

- `TaskEngine` now runs real goal tasks: a fresh bounded `AgentLoop`, profile-filtered read-only tools (`ops`, `research`, `repo`), max 6 turns, transcript/usage/evidence.
- Evidence is mandatory; a task with no tool evidence fails with “refusing to report success”.
- Markdown artifacts (200 KB cap) are stored and served via authenticated endpoints; task history supports `status=all`, detail, cancel, and usage.
- Chat tools `start_task` and `task_status` work; the persona prompt forbids claiming a tool result that did not return.
- Canned subagent output and fake `action` nodes were removed; missing tools/providers fail loudly.
- Clean-context DeepSeek check: a real `system_health` call, exact values in the final prose, no fabricated output; a no-tool question produced no tool rows; an unavailable tool produced an honest refusal.
- App model is **DeepSeek V4.1 Flash 1017** (`deepseek-v4.1-flash`, `opencode_go`), set as the durable host default.

## 6. Crons, DAG, swarms

- Crons: 1-minute automatic firing with real `system_health` output; preview/timezone (Kolkata shift); disable stops runs; enable/run-now/history/delete; a bad tool fails with “Tool not found”; two concurrent Run-now calls produced exactly one run.
- DAG: API-created nodes without positions are normalized; a real `system_health` action completed; a missing tool failed; the UI pan/zoom/select/run path works.
- Swarms: `sub_research` produced real Lens evidence with arXiv IDs; no “Executed directive” canned text; slots/refresh real.
- Scheduled LLM steps use the active model; a live job returned `OK` on `hy4-flash-free` before the DeepSeek switch, and the runner now carries `state.model` so the same path uses DeepSeek.

## 7. Approvals and `run_command`

- Later dismisses without resolving/executing; Approve resolves 200 and **automatically resumes** the turn with the same message id; the approved tool executes; Reject is terminal and does not resume.
- Old approved tool-call rows become `approved` with `executed:false` (never left `pending_approval`); the resumed call writes its own `succeeded` row.
- The approval modal blurs the composer on mount and ChatBase skips refocus while it is open; unit tests cover the focus behavior. The Later/Approve/Reject flow was verified on the prior device build. A final device recheck of the IME dismissal could not force a fresh modal (the command hash was already approved) and the phone locked behind its secure keyguard, so the visual keyboard-dismissal behavior remains a minor unverified UI detail; the modal buttons were reachable in the earlier device pass.
- `run_command` is approval-gated. On this host bwrap cannot create user namespaces; it falls back to `setpriv --no-new-privs` with explicit `sandboxed="setpriv"`/warning. `pwd`/`echo` execute with exit 0.

## 8. Renderer memory

Final fixed caps for this 3.6 GB device: **renderer 180.6 MiB, total 397.3 MiB**.

Both final runs pass:

| Gate | Run 1 | Run 2 |
|---|---|---|
| Renderer peak | **143.7 MiB** | **146.4 MiB** |
| Total peak | **288.7 MiB** | **293.1 MiB** |
| Host PID | stable | stable |
| App kills / exits 3 | 0 / 0 | 0 / 0 |
| Recoveries / fallback | 0 / 0 | 0 / 0 |
| Tile lines p3/p5/p6 | 0 | 0 |
| `chat:mounted` | 100 | 100 |
| FGS | 45/45/45 | 52/52/51 |
| 48 MP preview | filename tile, `preview:decode:end:0` | same |

Mechanisms:

- `onRenderProcessGone` injected via Wry's class extension; `Activity.recreate()` recovery in-process; background deferral; 2 auto-attempts/10 min; native fallback with in-process Retry.
- Short foreground service (`KeepAliveService`, `shortService`) in `onCreate`, 1 s delayed stop, pause-cancel; keeps the host at adj 51 behind Home/picker.
- 100-message render window with “Show earlier”; content-visibility on rows; HUD closes when the Executive Center opens.
- 24 MP preview guard (filename tile above it); server-side multipart 48 MP decode with libjpeg draft (50 MP guard); 640×480 viewfinder.
- Phone graph DPR 0.75, 8×6 spheres, top 300 nodes with a notice; total graph still searchable via Nodes.
- Renderer-death crash tests: both `didCrash=true` and `false`, 5 consecutive crashes, background deferral, loop guard, and in-process Retry pass; host PID unchanged and draft preserved.

## 9. Vision and camera

- Camera permission/runtime prompt, live 640×480/720p viewfinder, Snap & Analyze with OpenRouter `nvidia/nemotron-3.5-super-vl:free`.
- 48 MP multipart upload downsampled 8000×6000 → 1024×768 server-side; live 200 in 6.28 s earlier on the deployment.
- Upload >24 MP shows a filename/size tile and never decodes in the renderer; Analyze sends multipart. The final runs' Analyze returned 502 because OpenRouter's free-model daily quota was exhausted (429), not because of the app path; no 200 was faked.
- Artifacts: authenticated preview and Copy markdown work; the WebView blob Download is best-effort.

## 10. Residuals / gates

1. **OpenRouter free vision quota** — 429 `free-models-per-day`; Analyze returns 502 until quota reset. The code path, transport, and memory bounds are verified; a paid/alternate provider is an operational choice.
2. **`run_command` fallback** — bwrap is blocked by host user-namespace policy; the approval-gated `setpriv --no-new-privs` fallback has no filesystem/PID/network namespaces. Every result exposes `sandboxed`/`sandbox_warning`.
3. **FGS scope** — `shortService` is bounded to ~3 minutes per pause; it covers picker/Home, not indefinite background. Under extreme global memory pressure LMKD can still kill any app; the final two runs had zero kills.
4. **Robot motion/chime** — the compatibility firmware supports only `ping`/`led`; robot express/chime fail honestly. Extending the firmware is a separate flashed change.
5. **Long chat** — the 300-message load phase remains P1; the app now renders the latest 100 with “Show earlier.”
6. **IME dismissal** — implemented and unit-tested; the final device spot check was inconclusive because the test command hash was already approved and the phone locked behind its secure keyguard. The approval modal itself remains usable; recheck the keyboard visual when the phone is next unlocked.
7. **Public mirror** — paused; not updated in this cycle.

## 11. Evidence

- Design: `docs/superpowers/specs/2026-11-19-residual-hardening-design.md`
- Real agent tasks: `docs/superpowers/specs/2026-11-19-real-agent-tasks-design.md`
- Plans: `docs/superpowers/plans/2026-11-19-{led-compat-firmware,voice-auth,renderer-oom-p0}.md`
- Firmware: `firmware/table_robot_v2_potaeto/` (build, flash runbook, verification, Z scanner)
- Kokoro: `docs/benchmarks/tts-before.json`, `tts-after.json`
- Memory protocol: `docs/runbooks/renderer-memory-protocol.md`
- Reusable QA: `scripts/qa/` (phone-check, fgs-stress, runtime-check, memory-phase, lib, README, selftest)

## 12. Privacy

This report uses neutral host/device references. It contains no personal names, addresses, credentials, tokens, chat/memory content, camera imagery, or gallery data. The private memory store was not copied into the repository.
