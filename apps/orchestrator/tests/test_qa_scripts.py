"""Tests for the reusable phone/host QA scripts in ``scripts/qa``.

Everything here uses a fake ``adb`` and a fake ``curl``. No device, host, or
network access is required.

Covered:
  - serial resolution: one device, no device, multiple devices, explicit env
  - the preflight pass/fail path (health, unlock, FGS state)
  - keep-alive marker parsing
  - runtime classification: clean, controlled recovery, app death, fatal,
    renderer death without recovery, unrelated LMKD kill
  - argument validation for every script
  - ``bash -n`` on every script
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
QA_DIR = REPO_ROOT / "scripts" / "qa"
LIB = QA_DIR / "lib.sh"

PACKAGE = "com.potaeto.app"

PACKAGE_DUMP = f"""Packages:
  Package [{PACKAGE}] (abc):
    versionCode=42 minSdk=34 targetSdk=35
    versionName=1.2.3
    firstInstallTime=2026-11-19 10:00:00
    lastUpdateTime=2026-11-20 10:00:00
"""

FGS_RUNNING = f"""Activity Manager Service:
  ServiceRecord{{abc u0 {PACKAGE}/.KeepAliveService}}
    intent={{act=android.intent.action.MAIN}}
    isForeground=true
"""

FGS_STOPPED = f"""Activity Manager Service:
  ServiceRecord{{abc u0 {PACKAGE}/.KeepAliveService}}
    intent={{act=android.intent.action.MAIN}}
    isForeground=false
"""

FAKE_ADB = r"""#!/usr/bin/env bash
set -u
fixtures="${FAKE_ADB_FIXTURES:?}"
if [[ "${1:-}" == "-s" ]]; then
  shift 2
fi
cmd="$*"
read_fixture() {
  if [[ -f "$fixtures/$1" ]]; then cat "$fixtures/$1"; fi
}
case "$cmd" in
  devices) read_fixture devices.txt ;;
  get-state) printf 'device\n' ;;
  "shell dumpsys power") read_fixture power.txt ;;
  "shell dumpsys window policy") read_fixture policy.txt ;;
  "shell dumpsys window") read_fixture window.txt ;;
  "shell dumpsys package "*) read_fixture package.txt ;;
  "shell dumpsys activity services "*) read_fixture services.txt ;;
  "shell pidof "*) read_fixture pid.txt ;;
  "shell cat /proc/"*"/oom_score_adj") read_fixture adj.txt ;;
  "shell cmd package resolve-activity "*) printf 'com.potaeto.app/.MainActivity\n' ;;
  "shell input "*) : ;;
  "shell monkey "*) : ;;
  "shell am start "*) : ;;
  "logcat -d "*) read_fixture logcat.txt ;;
  *) : ;;
esac
"""

FAKE_CURL = r"""#!/usr/bin/env bash
set -u
if [[ -n "${FAKE_CURL_FAIL:-}" ]]; then
  exit 7
fi
cat "${FAKE_CURL_BODY:?}"
"""


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    fixtures = tmp_path / "fixtures"
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "ADB": str(tmp_path / "adb"),
        "FAKE_ADB_FIXTURES": str(fixtures),
        "POTAETO_CURL": str(tmp_path / "curl"),
        "POTAETO_PACKAGE": PACKAGE,
        "POTAETO_HOST_URL": "http://127.0.0.1:8010",
    }
    env.update(extra)
    return env


def _setup(tmp_path: Path, *, devices: str | None = None, fgs: str = FGS_STOPPED,
           pid: str = "4242", adj: str = "0", policy: str = "mIsShowing=false",
           power: str = "mWakefulness=Awake", package: str = PACKAGE_DUMP,
           health: str = '{"status":"ok","version":"0.1.0","db":"ok","uptime_sec":12.5}',
           **env_extra: str):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir(exist_ok=True)
    (fixtures / "devices.txt").write_text(
        devices if devices is not None else "List of devices attached\ndevice-alpha\tdevice\n\n"
    )
    (fixtures / "package.txt").write_text(package)
    (fixtures / "services.txt").write_text(fgs)
    (fixtures / "pid.txt").write_text(pid + "\n" if pid else "")
    (fixtures / "adj.txt").write_text(adj + "\n")
    (fixtures / "power.txt").write_text(power + "\n")
    (fixtures / "policy.txt").write_text(policy + "\n")
    (fixtures / "window.txt").write_text("mDreamingLockscreen=false\n")
    (fixtures / "logcat.txt").write_text("")

    adb = tmp_path / "adb"
    adb.write_text(FAKE_ADB)
    adb.chmod(0o755)

    curl = tmp_path / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    body = tmp_path / "health.json"
    body.write_text(health)
    return _env(tmp_path, FAKE_CURL_BODY=str(body), **env_extra)


def _run(script: str, args: list[str], env: dict[str, str], timeout: int = 60):
    return subprocess.run(
        ["bash", str(QA_DIR / script), *args],
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _source(script: str, env: dict[str, str], timeout: int = 30):
    """Run a bash snippet with lib.sh sourced; the snippet is passed via stdin."""
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; source "$1"; {script}', "_", str(LIB)],
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


# --------------------------------------------------------------------------
# Argument validation and syntax
# --------------------------------------------------------------------------


def test_all_scripts_pass_bash_n():
    scripts = sorted(QA_DIR.glob("*.sh")) + [REPO_ROOT / "scripts" / "qa-webview-mem.sh"]
    for script in scripts:
        proc = subprocess.run(
            ["bash", "-n", str(script)], text=True, capture_output=True, check=False
        )
        assert proc.returncode == 0, f"{script}: {proc.stderr}"


def test_help_documents_the_contract():
    env = {"PATH": "/usr/bin:/bin"}
    expectations = {
        "phone-check.sh": ["POTAETO_PHONE_SERIAL", "active model"],
        "fgs-stress.sh": ["--cycles", "POTAETO_UPLOAD_X", "oom_score_adj"],
        "runtime-check.sh": ["--duration", "controlled", "exit"],
        "memory-phase.sh": ["--allow-recovery", "--enforce", "ui"],
    }
    for script, needles in expectations.items():
        proc = _run(script, ["--help"], env)
        assert proc.returncode == 0, proc.stderr
        for needle in needles:
            assert needle.lower() in proc.stdout.lower(), (script, needle)


def test_argument_validation_fails_before_touching_a_device(tmp_path):
    env = {"PATH": "/usr/bin:/bin"}
    cases = [
        (["phone-check.sh", "--bogus"], 64),
        (["fgs-stress.sh", "--cycles", "0"], 64),
        (["fgs-stress.sh", "--cycles", "nope"], 64),
        (["fgs-stress.sh", "--picker"], 64),
        (["runtime-check.sh", "--duration", "0"], 64),
        (["runtime-check.sh", "--duration", "x"], 64),
        (["runtime-check.sh", "--logcat", "a", "--duration", "5"], 64),
        (["memory-phase.sh", "--duration", "0"], 64),
        (["memory-phase.sh", "--interval", "0"], 64),
        (["memory-phase.sh", "--bogus"], 64),
    ]
    for args, expected in cases:
        proc = _run(args[0], args[1:], env)
        assert proc.returncode == expected, (args, proc.returncode, proc.stderr)
        assert "ERROR" in proc.stderr


# --------------------------------------------------------------------------
# Device resolution
# --------------------------------------------------------------------------


def test_resolve_serial_accepts_one_device(tmp_path):
    env = _setup(tmp_path)
    proc = _source('qa_resolve_serial; printf "serial=%s\\n" "$QA_SERIAL"', env)
    assert proc.returncode == 0, proc.stderr
    assert "serial=device-alpha" in proc.stdout


def test_resolve_serial_fails_with_no_device(tmp_path):
    env = _setup(tmp_path, devices="List of devices attached\n\n")
    proc = _source("qa_resolve_serial", env)
    assert proc.returncode == 1
    assert "no authorized adb device" in proc.stderr


def test_resolve_serial_fails_with_multiple_devices_without_env(tmp_path):
    env = _setup(
        tmp_path,
        devices="List of devices attached\ndevice-alpha\tdevice\ndevice-beta\tdevice\n\n",
    )
    proc = _source("qa_resolve_serial", env)
    assert proc.returncode == 1
    assert "2 adb devices" in proc.stderr
    assert "POTAETO_PHONE_SERIAL" in proc.stderr
    # Serial values are not printed, even in the error.
    assert "device-alpha" not in proc.stderr + proc.stdout
    assert "device-beta" not in proc.stderr + proc.stdout


def test_explicit_serial_wins_with_multiple_devices(tmp_path):
    env = _setup(
        tmp_path,
        devices="List of devices attached\ndevice-alpha\tdevice\ndevice-beta\tdevice\n\n",
        POTAETO_PHONE_SERIAL="device-beta",
    )
    proc = _source('qa_resolve_serial; printf "serial=%s\\n" "$QA_SERIAL"', env)
    assert proc.returncode == 0, proc.stderr
    assert "serial=device-beta" in proc.stdout


def test_unauthorized_devices_are_ignored(tmp_path):
    env = _setup(
        tmp_path,
        devices="List of devices attached\ndevice-alpha\tunauthorized\n\n",
    )
    proc = _source("qa_resolve_serial", env)
    assert proc.returncode == 1
    assert "no authorized adb device" in proc.stderr


# --------------------------------------------------------------------------
# FGS marker parsing and preflight
# --------------------------------------------------------------------------


def test_fgs_markers_count_promotion(tmp_path):
    log = tmp_path / "cycle.log"
    log.write_text(
        "11-20 10:00:00.000 I/PotaetoKeepAlive: POTAETO_KEEPALIVE start requested\n"
        "11-20 10:00:00.040 I/PotaetoKeepAlive: POTAETO_KEEPALIVE foreground\n"
    )
    proc = subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$1"; qa_fgs_markers "$2"', "_", str(LIB), str(log)],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "requested=1" in proc.stdout
    assert "foreground=1" in proc.stdout
    assert "start_failed=0" in proc.stdout


def test_fgs_markers_report_blocked_and_missing(tmp_path):
    log = tmp_path / "cycle.log"
    log.write_text(
        "11-20 10:00:00.000 W/PotaetoKeepAlive: POTAETO_KEEPALIVE start blocked: IllegalStateException\n"
    )
    proc = subprocess.run(
        ["bash", "-c", 'set -euo pipefail; source "$1"; qa_fgs_markers "$2"', "_", str(LIB), str(log)],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "requested=0" in proc.stdout
    assert "foreground=0" in proc.stdout
    assert "blocked=1" in proc.stdout


def test_phone_check_passes_with_a_clean_device(tmp_path):
    env = _setup(tmp_path)
    proc = _run("phone-check.sh", [], env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS  device ready" in proc.stdout
    assert "PASS  host health" in proc.stdout
    assert "PASS: preflight clean" in proc.stdout
    assert "SKIP  active model" in proc.stdout


def test_phone_check_fails_when_keepalive_is_foreground(tmp_path):
    env = _setup(tmp_path, fgs=FGS_RUNNING)
    proc = _run("phone-check.sh", [], env)
    assert proc.returncode == 1
    assert "KeepAliveService is foreground" in proc.stderr


def test_phone_check_fails_when_locked(tmp_path):
    env = _setup(tmp_path, policy="mIsShowing=true")
    proc = _run("phone-check.sh", [], env)
    assert proc.returncode == 1
    assert "locked" in proc.stderr


def test_phone_check_fails_when_host_health_is_down(tmp_path):
    env = _setup(tmp_path, FAKE_CURL_FAIL="1")
    proc = _run("phone-check.sh", [], env)
    assert proc.returncode == 1
    assert "host health" in proc.stderr


# --------------------------------------------------------------------------
# Runtime classification
# --------------------------------------------------------------------------


def _classify(tmp_path: Path, text: str, host_pid: str = "4242"):
    log = tmp_path / "runtime.log"
    log.write_text(text)
    return subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$1"; qa_runtime_classify "$2" "$3"',
            "_",
            str(LIB),
            str(log),
            host_pid,
        ],
        env={"PATH": "/usr/bin:/bin", "POTAETO_PACKAGE": PACKAGE},
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_runtime_clean(tmp_path):
    proc = _classify(tmp_path, "I/ActivityManager: Start proc com.example.other\n")
    assert proc.returncode == 0, proc.stderr
    assert "classification=clean" in proc.stdout


def test_runtime_controlled_recovery(tmp_path):
    proc = _classify(
        tmp_path,
        "E/PotaetoRecovery: POTAETO_RENDERER_GONE\n"
        "I/chromium: Render process gone\n"
        "I/PotaetoRecovery: POTAETO_RENDERER_GONE manual retry\n",
    )
    assert proc.returncode == 2, proc.stderr
    assert "classification=controlled_renderer_recovery" in proc.stdout
    assert "renderer_gone=2" in proc.stdout


def test_runtime_uncontrolled_app_death(tmp_path):
    proc = _classify(
        tmp_path,
        "I/am_proc_died: [0,com.potaeto.app,4242]\n",
    )
    assert proc.returncode == 3, proc.stderr
    assert "classification=uncontrolled_app_death" in proc.stdout


def test_runtime_app_fatal(tmp_path):
    proc = _classify(
        tmp_path,
        "E/AndroidRuntime: FATAL EXCEPTION: main\n"
        "E/AndroidRuntime: Process: com.potaeto.app, PID: 4242\n",
    )
    assert proc.returncode == 4, proc.stderr
    assert "classification=app_or_js_fatal" in proc.stdout


def test_runtime_renderer_death_without_recovery(tmp_path):
    proc = _classify(tmp_path, "I/AwBrowserTerminator: render process died\n")
    assert proc.returncode == 5, proc.stderr
    assert "classification=renderer_death_without_recovery" in proc.stdout


def test_runtime_host_lmk_kill(tmp_path):
    proc = _classify(
        tmp_path,
        "I/lowmemorykiller: Kill 'com.potaeto.app' (4242), adj 900, size 12345\n",
    )
    assert proc.returncode == 3, proc.stderr
    assert "lmk_host=1" in proc.stdout


def test_runtime_unrelated_lmk_is_not_a_host_kill(tmp_path):
    proc = _classify(
        tmp_path,
        "I/lowmemorykiller: Kill 'com.example.other' (9999), adj 900\n",
    )
    assert proc.returncode == 0, proc.stderr
    assert "lmk_other=1" in proc.stdout
    assert "classification=clean" in proc.stdout


def test_runtime_tile_memory_limit(tmp_path):
    proc = _classify(tmp_path, "E/chromium: tile memory limits exceeded\n")
    assert proc.returncode == 6, proc.stderr
    assert "classification=tile_memory_exceeded" in proc.stdout


def test_runtime_check_accepts_controlled_recovery(tmp_path):
    log = tmp_path / "capture.log"
    log.write_text("E/PotaetoRecovery: POTAETO_RENDERER_GONE\n")
    proc = _run(
        "runtime-check.sh",
        ["--logcat", str(log), "--host-pid", "4242"],
        {"PATH": "/usr/bin:/bin", "POTAETO_PACKAGE": PACKAGE},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "controlled_renderer_recovery" in proc.stdout


def test_runtime_check_strict_recovery_exits_two(tmp_path):
    log = tmp_path / "capture.log"
    log.write_text("E/PotaetoRecovery: POTAETO_RENDERER_GONE\n")
    proc = _run(
        "runtime-check.sh",
        ["--logcat", str(log), "--host-pid", "4242", "--strict-recovery"],
        {"PATH": "/usr/bin:/bin", "POTAETO_PACKAGE": PACKAGE},
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_runtime_check_fails_on_fatal(tmp_path):
    log = tmp_path / "capture.log"
    log.write_text("E/AndroidRuntime: FATAL EXCEPTION: main\n")
    proc = _run(
        "runtime-check.sh",
        ["--logcat", str(log), "--host-pid", "4242"],
        {"PATH": "/usr/bin:/bin", "POTAETO_PACKAGE": PACKAGE},
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr


# --------------------------------------------------------------------------
# Memory wrapper
# --------------------------------------------------------------------------


def test_memory_phase_dry_run_prints_the_sampler_command(tmp_path):
    env = _setup(tmp_path)
    proc = _run(
        "memory-phase.sh",
        ["--phase", "cold-start", "--duration", "2", "--dry-run"],
        env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "qa-webview-mem.sh" in proc.stdout
    assert "--phase cold-start" in proc.stdout
    assert "DRY RUN" in proc.stdout
    # The serial is selected but not printed.
    assert "device-alpha" not in proc.stdout + proc.stderr


def test_memory_phase_rejects_a_bad_interval_before_device_resolution(tmp_path):
    proc = _run(
        "memory-phase.sh",
        ["--interval", "0"],
        {"PATH": "/usr/bin:/bin", "POTAETO_PACKAGE": PACKAGE},
    )
    assert proc.returncode == 64
    assert "greater than zero" in proc.stderr
