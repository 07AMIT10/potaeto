"""Tests for the resource snapshot script's unit/PID resolution."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "health-snapshot.sh"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "--user" ]]; then
  printf '%s\\n' "${FAKE_PID:?}"
else
  printf '0\\n'
fi
"""


def test_user_unit_fallback_resolves_pid_and_appends_log(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(FAKE_SYSTEMCTL)
    systemctl.chmod(0o755)

    log_path = tmp_path / "health.log"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "FAKE_PID": str(os.getpid()),
        "POTAETO_HEALTH_LOG": str(log_path),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT), "potaeto-core"],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    line = proc.stdout.strip()
    assert line.startswith("ts=")
    assert "unit=potaeto-core" in line
    assert f"pid={os.getpid()}" in line
    assert "rss_mb=" in line
    assert "cgroup_memory_mb=" in line
    assert "cpu_pct=" in line
    assert "mem_available_mb=" in line
    assert log_path.read_text(encoding="utf-8") == line + "\n"
