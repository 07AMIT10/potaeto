"""``scripts/qa-webview-mem.sh`` must sample this app's own WebView renderer.

The renderer is an isolated process whose name embeds the owning app uid
(``.../u0a369i690``). Another app's WebView renderer - Chrome's, for instance -
lives under a different tag (``.../u0a200i-9000``). Naively taking the first
``sandboxed_process`` row measures the wrong process, so these tests pin the
resolver to the uid tag and require a hard failure when it cannot be found.

The fixtures copy the line shapes captured from a real device dumpsys.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "qa-webview-mem.sh"
PACKAGE = "com.potaeto.app"

HOST_PID = 18538
APP_UID = 10369
RENDERER_PID = 18623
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
