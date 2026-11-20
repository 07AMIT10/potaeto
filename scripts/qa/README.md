# Phone + host QA helpers

Small, documented wrappers for the repeated checks around the Android WebView
renderer and the short foreground-service keep-alive. They are read-only except
where an action is explicit (`fgs-stress.sh` sends Home/Back/tap, and
`memory-phase.sh` only samples while you drive the UI).

Nothing here deploys, installs, or builds. Nothing here needs an API key or
cookie. No host address, device serial, or screen coordinate is hard-coded.

## Quick start

```bash
# 1. One device attached, app installed and open.
scripts/qa/phone-check.sh

# 2. Keep-alive stress: 10 Home/return cycles.
scripts/qa/fgs-stress.sh --cycles 10

# 3. Runtime window, 120 s, while you exercise the app.
scripts/qa/runtime-check.sh --duration 120

# 4. Renderer memory for one phase (manual UI driving).
scripts/qa/memory-phase.sh \
  --phase cold-start --duration 60 --interval 5 --allow-recovery \
  --out ~/qa/mem-run1-cold.csv --logcat ~/qa/mem-run1-cold.log
```

Run from the repository root (or use the full path to the script). All scripts
are POSIX-ish bash and need `adb`, `curl`, and `python3` on `PATH`.

## Environment contract

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `ADB` | all | `adb` | adb binary |
| `POTAETO_PHONE_SERIAL` | all | auto-detect | required when more than one device is attached |
| `POTAETO_PACKAGE` | all | `com.potaeto.app` | app package id |
| `POTAETO_HOST_URL` | `phone-check` | `http://127.0.0.1:8010` | public host base URL |
| `POTAETO_CURL` | `phone-check` | `curl` | curl binary (tests use a fake) |
| `POTAETO_HEALTH_TIMEOUT` | `phone-check` | `5` | health request timeout, seconds |
| `POTAETO_EXPECT_VERSION` | `phone-check` | unset | fail if the device version differs |
| `POTAETO_UPLOAD_X`, `POTAETO_UPLOAD_Y` | `fgs-stress --picker` | unset | upload-button tap coordinates |
| `POTAETO_FGS_WAIT_SEC` | `fgs-stress` | `5` | wait for `start requested` + `foreground` |
| `POTAETO_RETURN_WAIT_SEC` | `fgs-stress` | `3` | window for adj to return to 0 |
| `POTAETO_BEHIND_ADJ_MAX` | `fgs-stress` | `100` | highest acceptable background adj |
| `POTAETO_RETURN_ADJ_MAX` | `fgs-stress` | `0` | highest acceptable foreground adj |
| `POTAETO_PICKER_WAIT_SEC` | `fgs-stress --picker` | `1` | pause after the upload tap |
| `POTAETO_HOST_PID` | `runtime-check` | unset | host PID for offline `--logcat` analysis |

Device selection: with no `POTAETO_PHONE_SERIAL`, the scripts accept exactly one
attached device in the `device` state. Zero or multiple devices is a hard error;
the error prints a count, never a serial. When set, the variable is validated
with `adb -s`.

`POTAETO_HOST_URL` defaults to loopback because the core normally listens on
`127.0.0.1:8010`. For a remote host use your own URL, for example
`https://potaeto.example.com` (documentation placeholder).

## What each script does

### `phone-check.sh`

One-shot preflight, no actions:

- resolves one device and verifies it answers;
- screen awake and keyguard not showing;
- package installed (`versionName`, `versionCode`, `lastUpdateTime`);
- public `/v1/health` returns `status=ok` and `db=ok`;
- host process PID resolves and `oom_score_adj` is `0` in the foreground;
- `KeepAliveService` is not already foreground (`--allow-fgs` accepts it).

It deliberately reports two things as **not checked**:

- **active model** — `GET /v1/models` is authenticated, and this tooling does
  not handle secrets;
- **DB schema** — only visible on the host, not from the device.

### `fgs-stress.sh`

Runs `N` Home/return cycles (default 10). The app is launched first, so a
force-stopped app is safe to start from. Each cycle:

1. clears logcat, sends Home;
2. waits for `POTAETO_KEEPALIVE start requested` and
   `POTAETO_KEEPALIVE foreground`;
3. checks the host `oom_score_adj`: `> 0` and `<= POTAETO_BEHIND_ADJ_MAX`
   (the reference device sits near `51`; a cached host near `900` fails);
4. checks `dumpsys activity services` says `isForeground=true`;
5. returns to the app and waits for `oom_score_adj <= 0`;
6. scans the cycle log for `ForegroundServiceDidNotStartInTimeException`,
   `FATAL EXCEPTION`, `am_proc_died <package>`, and keep-alive start failures.

`--picker` taps `POTAETO_UPLOAD_X/Y` and cancels with Back before the Home
cycle. The coordinates are configuration because the layout is device/theme
specific; there is no hard-coded button position. A mistimed tap shows up as a
missing `start requested` marker.

Logs go to a temp directory and are removed on exit. Use `--out-dir DIR` to keep
them; keep that directory outside the repository.

Not automated: opening/choosing in the system picker, proving the picker is
visible, installing the APK.

### `runtime-check.sh`

Scans a logcat window for:

```
AwBrowserTerminator | Render process | FATAL EXCEPTION
ForegroundServiceDidNotStartInTimeException
POTAETO_RENDERER_GONE | lowmemorykiller | lmkd | tile memory limits
```

It also samples the host PID. With `--duration` it captures live and checks PID
stability every second; without it, it scans the last 3000 lines. `--logcat`
analyzes an existing capture (with `--host-pid` if you know the PID).

Classification:

| Result | Meaning | Exit |
|---|---|---|
| `clean` | no death/fatal markers | `0` |
| `controlled_renderer_recovery` | `POTAETO_RENDERER_GONE`, host PID stable | `0` (or `2` with `--strict-recovery`) |
| `uncontrolled_app_death` | host PID changed/lost, host LMKD kill, `am_proc_died`, FGS timeout | `3` |
| `app_or_js_fatal` | app/JS `FATAL EXCEPTION` / uncaught error | `4` |
| `renderer_death_without_recovery` | `AwBrowserTerminator`/`Render process` with no marker | `5` |
| `tile_memory_exceeded` | `tile memory limits` line present | `6` |

A controlled recovery is accepted only when the marker is present and the host
PID did not change. It is printed and counted; it is never hidden. Logcat is
device-wide, so unrelated system fatals can still fail the run — run it while
only this app is under test.

### `memory-phase.sh`

Resolves one device, exports `ANDROID_SERIAL`, prints the exact
`scripts/qa-webview-mem.sh` command (serial omitted), and runs it unchanged.
Flags: `--phase`, `--duration`, `--interval`, `--out`, `--logcat`,
`--allow-recovery`, `--enforce`, `--dry-run`.

The sampler keeps its own exit codes and caps:

| Exit | Meaning |
|---|---|
| `0` | sampling completed; caps met (or breached without `--enforce`) |
| `1` | setup/sampling error (no device, host PID, or isolated renderer) |
| `2` | a cap was breached and `--enforce` was set |
| `3` | uncontrolled app death (host PID changed/disappeared, no renderer return) |

Do **not** use `--allow-recovery` on the pre-change baseline. UI phases are not
automated: the wrapper samples while you drive the picker, 48 MP, chat, and
graph by hand.

## Honest recording rule

Write down what happened, including the boring failures:

- An incomplete run is **incomplete**, not a pass. Missing PID, missing phase,
  or a stopped capture is recorded as incomplete.
- A controlled renderer recovery is recorded with its count
  (`recoveries=<n>`). It is not a clean run and it is not erased.
- A cap breach, uncontrolled app death, or renderer death without recovery is a
  failed run even if most cycles passed.
- The 300-message chat phase and OS trim handling remain known gaps; a surviving
  renderer does not make them passes.
- Do not relax caps, adj thresholds, or `--cycles` to turn a failure into a
  pass.

## Output and PII

- Keep CSV, logcat, and screenshots outside the repository (for example under
  `~/qa/`); never commit them.
- Screenshots (`adb exec-out screencap`) can contain chat, camera, or personal
  content. `qa_shot` writes the file but never uploads it.
- Scripts never print the device serial. `phone-check` prints package version,
  health, PIDs, and adj only.
- If you need to share a transcript, share the `QA_MARKER` / `RESULT` lines and
  counts, not raw logcat.

## Selftest

```bash
scripts/qa/selftest.sh
```

It runs `bash -n` on every script and the pytest suite in
`apps/orchestrator/tests/test_qa_scripts.py` (fake `adb` and fake `curl`; no
device or host access). The same tests cover serial resolution, the no/multiple
device failures, FGS marker parsing, runtime classification, and argument
validation.
