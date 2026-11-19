"""``scripts/qa-webview-mem.sh`` must sample this app's own WebView renderer.

The renderer is an isolated process whose name embeds the owning app uid
(``.../u0a369i690``). Another app's WebView renderer - Chrome's, for instance -
lives under a different tag (``.../u0a200i-9000``). Naively taking the first
``sandboxed_process`` row measures the wrong process, so these tests pin the
resolver to the uid tag and require a hard failure when it cannot be found.

The fixtures copy the line shapes captured from a real device dumpsys.

A post-fix build recreates the Activity from ``onRenderProcessGone``: the
renderer PID changes while the host PID stays. ``--allow-recovery`` must accept
exactly that, and must still fail hard when the host PID changes or no renderer
returns (exit 3, an uncontrolled app death).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "qa-webview-mem.sh"
PACKAGE = "com.potaeto.app"

HOST_PID = 18538
APP_UID = 10369
RENDERER_PID = 18623
RECOVERY_RENDERER_PID = 18777
FOREIGN_PID = 21707

APP_STATUS = f"""Name:\t{PACKAGE}
Uid:\t{APP_UID}\t{APP_UID}\t{APP_UID}\t{APP_UID}
VmRSS:\t   60000 kB
RssAnon:\t   40000 kB
VmSwap:\t   20000 kB
"""

RENDERER_STATUS = """Name:\tcom.google.android.webview:sandboxed_process0
Uid:\t99690\t99690\t99690\t99690
VmRSS:\t   50000 kB
RssAnon:\t   30000 kB
VmSwap:\t   10000 kB
"""

FOREIGN_STATUS = """Name:\tcom.google.android.webview:sandboxed_process0
Uid:\t90200\t90200\t90200\t90200
VmRSS:\t   90000 kB
RssAnon:\t   80000 kB
VmSwap:\t    5000 kB
"""

MEMINFO = """MemTotal:        3698548 kB
MemFree:          144528 kB
MemAvailable:     697288 kB
"""

APP_ISOLATED_LINE = (
    f"  *APP* UID 99690 ProcessRecord{{77a0eca {RENDERER_PID}:"
    "com.google.android.webview:sandboxed_process0:"
    "org.chromium.content.app.SandboxedProcessService0:0/u0a369i690}"
)
FOREIGN_ISOLATED_LINE = (
    f"  *APP* UID 90200 ProcessRecord{{8afefe {FOREIGN_PID}:"
    "com.google.android.webview:sandboxed_process0:"
    "org.chromium.content.app.SandboxedProcessService0:0/u0a200i-9000}"
)

FAKE_ADB = r"""#!/usr/bin/env bash
set -u
fixtures="${FAKE_ADB_FIXTURES:?}"
case "$*" in
  get-state) printf 'device\n' ;;
  "shell pidof __PACKAGE__") printf '__HOST_PID__\n' ;;
  "shell cat /proc/__HOST_PID__/status") cat "$fixtures/app_status" ;;
  "shell cat /proc/__RENDERER_PID__/status") cat "$fixtures/rend_status" ;;
  "shell cat /proc/__FOREIGN_PID__/status") cat "$fixtures/foreign_status" ;;
  "shell cat /proc/meminfo") cat "$fixtures/meminfo" ;;
  "shell dumpsys activity processes __PACKAGE__") cat "$fixtures/dumpsys_pkg" ;;
  "shell dumpsys activity processes") cat "$fixtures/dumpsys_global" ;;
  "shell ps -A -o PID,USER,NAME") cat "$fixtures/ps_user" ;;
  "shell ps -A -o PID,NAME") cat "$fixtures/ps" ;;
  *) printf '' ;;
esac
"""

# A stateful fake adb for renderer-recovery scenarios. After
# `samples_before_change` successful renderer /proc reads the renderer is gone;
# what happens next is driven by the scenario: a replacement renderer, a changed
# host PID, or nothing at all.
FAKE_ADB_RECOVERY = r'''#!/usr/bin/env python3
import json
import os
import sys

fixtures = os.environ["FAKE_ADB_FIXTURES"]
with open(os.path.join(fixtures, "scenario.json"), encoding="utf-8") as fh:
    sc = json.load(fh)
state_path = os.path.join(fixtures, "state")


def read_int(name):
    try:
        with open(os.path.join(state_path, name), encoding="utf-8") as fh:
            return int(fh.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def bump(name):
    count = read_int(name) + 1
    with open(os.path.join(state_path, name), "w", encoding="utf-8") as fh:
        fh.write(str(count))
    return count


def rotated():
    return read_int("rend_reads") >= sc["samples_before_change"]


def host_pid():
    if rotated():
        return sc["host_pid_after"]
    return sc["host_pid"]


def renderers():
    if not rotated():
        return [sc["renderer_pid"]]
    return [pid for pid in [sc.get("renderer_pid_after")] if pid]


def status(pid):
    if pid == host_pid():
        return sc["app_status"]
    if pid == sc["host_pid"] and sc.get("keep_old_host_status"):
        return sc["app_status"]
    if pid in renderers():
        if not rotated():
            bump("rend_reads")
        return sc["rend_status"]
    return None


def isolated_line(pid):
    return (
        "  *APP* UID 99690 ProcessRecord{77a0eca %d:"
        "com.google.android.webview:sandboxed_process0:"
        "org.chromium.content.app.SandboxedProcessService0:0/u0a369i690}" % pid
    )


cmd = " ".join(sys.argv[1:])
if cmd == "get-state":
    print("device")
elif cmd == "shell pidof " + sc["package"]:
    host = host_pid()
    if host:
        print(host)
elif cmd == "shell cat /proc/meminfo":
    sys.stdout.write(sc["meminfo"])
elif cmd.startswith("shell cat /proc/") and cmd.endswith("/status"):
    proc_pid = int(cmd.split("/proc/", 1)[1].split("/", 1)[0])
    text = status(proc_pid)
    if text:
        sys.stdout.write(text)
elif cmd.startswith("shell dumpsys activity processes"):
    for renderer in renderers():
        print(isolated_line(renderer))
'''


def _ps_from(dumpsys: str) -> str:
    """Turn ProcessRecord lines into the table `ps -A` would print."""
    rows = []
    for chunk in dumpsys.split("ProcessRecord{"):
        head = chunk.split("}", 1)[0]
        if ":" not in head:
            continue
        pid, name = head.split(":", 1)
        if not pid.split() or not pid.strip().split()[-1].isdigit():
            continue
        rows.append((int(pid.strip().split()[-1]), name))
    seen, lines = set(), []
    for pid, name in sorted(rows):
        if pid in seen:
            continue
        seen.add(pid)
        lines.append(f"{pid} {name}")
    return "\n".join(lines) + ("\n" if lines else "")


def _run(tmp_path: Path, dumpsys_pkg: str, dumpsys_global: str):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "app_status").write_text(APP_STATUS)
    (fixtures / "rend_status").write_text(RENDERER_STATUS)
    (fixtures / "foreign_status").write_text(FOREIGN_STATUS)
    (fixtures / "meminfo").write_text(MEMINFO)
    (fixtures / "dumpsys_pkg").write_text(dumpsys_pkg)
    (fixtures / "dumpsys_global").write_text(dumpsys_global)
    ps_rows = f"{HOST_PID} {PACKAGE}\n" + _ps_from(dumpsys_global)
    (fixtures / "ps").write_text(ps_rows)
    (fixtures / "ps_user").write_text(ps_rows.replace(" 18538 ", " 18538 u0_a369 ", 1))

    fake = tmp_path / "adb"
    fake.write_text(
        FAKE_ADB.replace("__PACKAGE__", PACKAGE)
        .replace("__HOST_PID__", str(HOST_PID))
        .replace("__RENDERER_PID__", str(RENDERER_PID))
        .replace("__FOREIGN_PID__", str(FOREIGN_PID))
    )
    fake.chmod(0o755)

    csv = tmp_path / "mem.csv"
    proc = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--phase",
            "test",
            "--duration",
            "2",
            "--interval",
            "1",
            "--out",
            str(csv),
        ],
        env={
            "ADB": str(fake),
            "FAKE_ADB_FIXTURES": str(fixtures),
            "PACKAGE": PACKAGE,
            "PATH": "/usr/bin:/bin",
        },
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    return proc, csv


def _rend_pids(csv: Path) -> list[str]:
    rows = csv.read_text().strip().splitlines()[1:]
    return [row.split(",")[7] for row in rows if row]


def _run_scenario(tmp_path: Path, scenario: dict, extra_args=()):
    """Run the sampler against the stateful fake adb."""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "state").mkdir()
    data = {
        "package": PACKAGE,
        "host_pid": HOST_PID,
        "renderer_pid": RENDERER_PID,
        "samples_before_change": 1,
        "host_pid_after": HOST_PID,
        "renderer_pid_after": RECOVERY_RENDERER_PID,
        "keep_old_host_status": False,
        "app_status": APP_STATUS,
        "rend_status": RENDERER_STATUS,
        "meminfo": MEMINFO,
        **scenario,
    }
    (fixtures / "scenario.json").write_text(json.dumps(data))

    fake = tmp_path / "adb"
    fake.write_text(FAKE_ADB_RECOVERY)
    fake.chmod(0o755)

    csv = tmp_path / "mem.csv"
    proc = subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--phase",
            "test",
            "--duration",
            "2",
            "--interval",
            "1",
            "--out",
            str(csv),
            *extra_args,
        ],
        env={
            "ADB": str(fake),
            "FAKE_ADB_FIXTURES": str(fixtures),
            "PACKAGE": PACKAGE,
            "PATH": "/usr/bin:/bin",
            "RECOVERY_WAIT_SEC": "2",
        },
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    return proc, csv


def test_allow_recovery_accepts_a_new_renderer_with_the_same_host(tmp_path):
    proc, csv = _run_scenario(
        tmp_path,
        {"renderer_pid_after": RECOVERY_RENDERER_PID},
        extra_args=["--allow-recovery"],
    )

    assert proc.returncode == 0, proc.stderr
    pids = _rend_pids(csv)
    assert pids, proc.stderr
    assert pids[0] == str(RENDERER_PID)
    assert set(pids) == {str(RENDERER_PID), str(RECOVERY_RENDERER_PID)}
    assert "EVENT renderer_gone" in proc.stderr
    assert f"old={RENDERER_PID} new={RECOVERY_RENDERER_PID}" in proc.stderr
    assert f"host={HOST_PID}" in proc.stderr
    assert "EVENT renderer_recovery" in proc.stderr
    assert "recoveries=1" in proc.stderr
    assert "host_pid_stable=yes" in proc.stderr

    # No zero rows: every emitted row carries both PIDs and real numbers.
    for row in csv.read_text().strip().splitlines()[1:]:
        columns = row.split(",")
        assert len(columns) == 15
        assert columns[2] == str(HOST_PID)
        assert columns[7] not in {"", "0"}


def test_allow_recovery_fails_when_the_host_pid_changes(tmp_path):
    # The old host /proc entry still answers briefly, so the sampler reaches the
    # renderer gap, then sees the app restarting underneath it.
    proc, csv = _run_scenario(
        tmp_path,
        {
            "renderer_pid_after": RECOVERY_RENDERER_PID,
            "host_pid_after": HOST_PID + 463,
            "keep_old_host_status": True,
        },
        extra_args=["--allow-recovery"],
    )

    assert proc.returncode == 3, proc.stderr
    assert "uncontrolled app death" in proc.stderr
    assert f"host pid changed from {HOST_PID}" in proc.stderr
    assert "host_pid_stable=no" in proc.stderr
    assert str(RECOVERY_RENDERER_PID) not in {p for p in _rend_pids(csv) if p}


def test_allow_recovery_fails_when_no_renderer_returns(tmp_path):
    proc, csv = _run_scenario(
        tmp_path,
        {"renderer_pid_after": None, "samples_before_change": 1},
        extra_args=["--allow-recovery"],
    )

    assert proc.returncode == 3, proc.stderr
    assert "uncontrolled app death" in proc.stderr
    assert "no isolated WebView renderer" in proc.stderr
    assert "recoveries=0" in proc.stderr
    assert "host_pid_stable=yes" in proc.stderr
    for row in csv.read_text().strip().splitlines()[1:]:
        assert row.split(",")[7] == str(RENDERER_PID)


def test_a_renderer_gap_without_allow_recovery_stays_a_hard_failure(tmp_path):
    proc, csv = _run_scenario(
        tmp_path,
        {"renderer_pid_after": RECOVERY_RENDERER_PID},
    )

    assert proc.returncode == 1, proc.stderr
    assert "disappeared during sampling" in proc.stderr
    assert "--allow-recovery" in proc.stderr
    assert "EVENT renderer_recovery" not in proc.stderr
    assert set(_rend_pids(csv)) == {str(RENDERER_PID)}


def test_a_normal_run_reports_zero_recoveries_and_a_stable_host(tmp_path):
    proc, csv = _run(
        tmp_path,
        dumpsys_pkg=APP_ISOLATED_LINE + "\n",
        dumpsys_global=FOREIGN_ISOLATED_LINE + "\n" + APP_ISOLATED_LINE + "\n",
    )

    assert proc.returncode == 0, proc.stderr
    assert "recoveries=0" in proc.stderr
    assert "host_pid_stable=yes" in proc.stderr
    assert "EVENT renderer_gone" not in proc.stderr
    assert set(_rend_pids(csv)) == {str(RENDERER_PID)}


def test_help_documents_recovery_flag_and_exit_codes():
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--help"],
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "--allow-recovery" in proc.stdout
    assert "Exit codes:" in proc.stdout
    assert "Uncontrolled app death" in proc.stdout


def test_resolver_picks_the_app_isolated_process_not_the_first_sandbox(tmp_path):
    # The foreign renderer is listed first, so a "first sandboxed_process" scan
    # would pick it. The uid tag must win.
    proc, csv = _run(
        tmp_path,
        dumpsys_pkg=APP_ISOLATED_LINE + "\n",
        dumpsys_global=FOREIGN_ISOLATED_LINE + "\n" + APP_ISOLATED_LINE + "\n",
    )

    assert proc.returncode == 0, proc.stderr
    pids = _rend_pids(csv)
    assert pids, proc.stderr
    assert set(pids) == {str(RENDERER_PID)}


def test_resolver_uses_the_global_dump_when_package_filter_is_empty(tmp_path):
    proc, csv = _run(
        tmp_path,
        dumpsys_pkg="",
        dumpsys_global=FOREIGN_ISOLATED_LINE + "\n" + APP_ISOLATED_LINE + "\n",
    )

    assert proc.returncode == 0, proc.stderr
    assert set(_rend_pids(csv)) == {str(RENDERER_PID)}


def test_resolver_fails_instead_of_measuring_a_foreign_renderer(tmp_path):
    proc, csv = _run(
        tmp_path,
        dumpsys_pkg="",
        dumpsys_global=FOREIGN_ISOLATED_LINE + "\n",
    )

    assert proc.returncode != 0
    assert "no isolated WebView renderer" in proc.stderr
    assert not csv.exists() or str(FOREIGN_PID) not in csv.read_text()


def test_resolver_fails_when_no_renderer_exists(tmp_path):
    proc, csv = _run(tmp_path, dumpsys_pkg="", dumpsys_global="")

    assert proc.returncode != 0
    assert "no isolated WebView renderer" in proc.stderr
    assert not csv.exists()
