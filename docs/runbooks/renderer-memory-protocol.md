# Renderer Memory Measurement Protocol

**Date:** 2026-11-19
**Scope:** Android WebView renderer and app host process for the Potaeto APK.
**Applies to:** Release 5 residual hardening, Track C (P0 renderer memory).

This protocol replaces host-only memory evidence. `dumpsys meminfo <package>`
reports the app host process; the WebView renderer is a separate sandboxed
process and must be sampled on its own. Follow the run order exactly, keep the
caps fixed, and record misses as misses.

## 1. Preconditions

- One authorized Android device with the app installed. No other device may be
  attached to `adb` during a run.
- Record, per run, before sampling:
  - `adb shell cat /proc/meminfo | grep -E 'MemTotal|MemAvailable'`
  - `adb shell getprop ro.build.version.release` (Android version)
  - `adb shell dumpsys webviewupdate | grep -E 'Current WebView package|versionName'`
  - the APK version (`adb shell dumpsys package <package> | grep versionName`)
- Confirm both PIDs resolve:
  - host: `adb shell pidof <package>`
  - renderer: `adb shell ps -A -o PID,NAME | grep -E 'sandboxed_process.*webview'`
  - fallback: `adb shell dumpsys activity processes <package> | grep -oE '[0-9]+:[^ ]*sandboxed_process[^ ]*'`
- Record the AVD situation explicitly:
  `emulator -list-avds`. If the command is unavailable or the list is empty,
  record **"no 2 GB AVD available"** (the `emulator` package is not installed in
  this environment, so no AVD is created for this cycle).
- Logcat must be reachable: `adb logcat -d -t 5` prints lines.

## 2. Fixed caps

These values are normative and are not relaxed mid-run:

```
CAP_RENDERER = min(300 MB, 0.05 × MemTotal)
CAP_TOTAL    = min(650 MB, 0.11 × MemTotal)      # host PMF + renderer PMF
idle creep   ≤ +25 MB and ≤ 1.10 × the pre-phase value, 60 s after each phase
cross-run    cold-start baseline within ±25 MB of run 1; slope < 5 MB/run
```

No MB value is hard-coded in the script. `scripts/qa-webview-mem.sh` reads
`MemTotal` from the device and computes both caps at run time; its stderr
summary prints the effective kB values. PMF means `RssAnon + VmSwap` and
`total_pmf_kb` is host PMF + renderer PMF.

## 3. Instrumentation

### Per-process PMF

```bash
adb shell cat /proc/<host-pid>/status   | grep -E 'VmRSS|RssAnon|VmSwap'
adb shell cat /proc/<renderer-pid>/status | grep -E 'VmRSS|RssAnon|VmSwap'
```

PMF is `RssAnon + VmSwap` for each process. Never label the host PMF as the
total. The renderer columns stay empty if no renderer PID exists; during a
protocol run a missing renderer PID is a failure to investigate, not a pass.

### Sampler

```bash
scripts/qa-webview-mem.sh \
  --phase <phase-name> --duration 60 --interval 5 \
  --out mem-<run>-<phase>.csv --logcat mem-<run>-<phase>.log

# Spike window (picker, 48 MP decode):
scripts/qa-webview-mem.sh \
  --phase <phase-name>-spike --duration 10 --interval 0.25 \
  --out mem-<run>-<phase>-spike.csv --logcat mem-<run>-<phase>-spike.log
```

The CSV header is fixed; `--out` appends and writes the header only for a new
file. Without `--out` the CSV goes to stdout, so keep stderr for caps and peaks.
`--enforce` exits `2` on a cap breach.

### Logcat filter and JS markers

The sampler filters:

```
POTAETO_MEM|AwBrowserTerminator|Render process|lowmemorykiller|lmkd|tile memory limits
```

| Marker | Emitted when |
|---|---|
| `vis:hidden` / `vis:visible` | App visibility or `pagehide`/`pageshow` transition |
| `cam:start` / `cam:stop` | Camera stream attached / stopped |
| `preview:decode:start` / `preview:decode:end:<bytes>` | Bounded 320 px preview decode |
| `analyze:start` / `analyze:end` | Vision analysis request |
| `gl:create` / `gl:dispose` | WebGL renderer created / disposed |
| `trim:<level>` | JS received `potaeto:trim` (receive point only) |
| `chat:mounted:<n>` | Classic chat bubble count changed |
| `graph:nodes:<n>` | Memory graph node count changed |

`trim:<level>` cannot come from the OS yet. The native `onTrimMemory` bridge is
P2; until it exists, only an injected event (test or devtools) produces this
marker. Do not treat its absence as a failure and do not claim OS trim handling.

## 4. Run order

1. **Run 0 — pre-change baseline** on the current build, before installing the
   P0 fixes. This is the first renderer measurement, not evidence of a
   reduction.
2. Install the P0 build.
3. **Run 1 and Run 2 — post-fix**, each from a cold start (force-stop, then
   launch; do not reuse a warm process).
4. **Run 3 — optional 2 GB AVD** only if a 2 GB AVD already exists. If none is
   available, record "no 2 GB AVD available"; do not create one for this cycle.

Each run records host and renderer PID/PMF, the phase logs, and the summary
table. A run with a renderer restart, a missing PID, or a breached cap is a
failed run, not a pass with notes.

## 5. Phases

Run these phases in order. After each phase, wait 60 s and take an idle
checkpoint; compare it with the pre-phase value under the idle-creep rule.

0. **Cold start.** Launch, wait for the chat surface, sample 60 s.
1. **Trim injection.** `adb shell am send-trim-memory <package> HIDDEN`,
   then `RUNNING_LOW`, then `RUNNING_CRITICAL`. Note that the JS `trim:<level>`
   marker cannot fire until the P2 native bridge exists.
2. **Picker ×10.** Open the system picker through the Vision HUD, cancel ten
   times. Run a 0.25 s spike window across the picker round-trips.
3. **48 MP ×5.** Analyze a 48 MP image five times. Use 250 ms sampling for the
   decode windows and check for `tile memory limits exceeded`.
4. **Background ×10.** Send the app to the background ten times, returning to
   the foreground each time; watch `vis:` and camera markers.
5. **300-message chat.** Classic view with a 300-message conversation. This is
   a **known P1 gap** (no history windowing yet) and is never recorded as a
   pass, even when the renderer survives.
6. **Graph orbit/zoom.** Memory graph 3D orbit and zoom for 60 s, then toggle
   to 2D and back. Check `graph:nodes:` and `gl:` markers.
7. **15 min endurance.** Leave the app open and idle for 15 minutes, then take
   the final idle checkpoint.

## 6. Pass/fail

A run passes only when all of these hold:

- Host and renderer PIDs are unchanged for the whole run.
- Logcat has no renderer-kill line naming either PID: no
  `AwBrowserTerminator`, no `Render process` death, no `lowmemorykiller`/`lmkd`
  kill for the app or renderer.
- Both peaks are under the computed caps: `renderer_peak_pmf ≤ CAP_RENDERER`
  and `total_peak_pmf ≤ CAP_TOTAL`.
- Idle creep after each phase is within `+25 MB` and `1.10 ×` the pre-phase
  value.
- Cross-run cold-start baseline is within `±25 MB` of run 1 and the slope is
  `< 5 MB/run`.
- `adb shell dumpsys meminfo <package> | grep -E 'WebViews|Activities'` shows
  `WebViews: 1` and `Activities ≤ 2`.
- Zero `tile memory limits exceeded` lines in phases 3, 5, and 6.

Phase 5 remains a known P1 gap. Do not use it to claim a pass.

## 7. Cannot be claimed

- Not "OOM fixed" and not "cannot be killed". Android may still reclaim the
  renderer under sustained pressure.
- Not a renderer reduction from host-only numbers.
- Not renderer-death recovery: Wry 0.57.2 does not implement
  `onRenderProcessGone`.
- Not OS trim handling before the P2 native bridge exists.
- Not a long-session pass before P1 chat-history windowing.
- Not a 2 GB emulator result unless that emulator run actually executed.

The honest claim is a bounded footprint measured on both host and renderer,
with the 300-message phase recorded as a known P1 gap.

## 8. Artifacts

- Keep per-run files outside the repository:
  `mem-<run>-<phase>.csv` and `mem-<run>-<phase>.log`.
- Only summary tables (PIDs, peaks, caps, pass/fail) go into the QA report.
- Never commit camera imagery, chat content, device serials, hostnames, account
  ids, tokens, or raw logcat dumps.
