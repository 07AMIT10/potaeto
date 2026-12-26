"""Smoke test for the reproducible MCP benchmark script."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "mcp_bench.py"


def test_benchmark_script_service_and_stdio_modes():
    assert SCRIPT.is_file()
    service = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--mode",
            "service",
            "--iterations",
            "1",
            "--warmup",
            "0",
            "--scale",
            "0.05",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert service.returncode == 0, service.stderr
    data = json.loads(service.stdout)
    assert data["mode"] == "service"
    assert data["dataset"]["journal_entries"] >= 1
    for op in (
        "search_common",
        "recall_common",
        "get_journal",
        "get_movement",
        "list_movement",
        "timeline_30d",
        "overview",
        "query_count",
    ):
        assert op in data["operations"], op
        assert data["operations"][op]["n"] == 1
        assert data["operations"][op]["p50_ms"] >= 0

    stdio = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--mode",
            "stdio",
            "--iterations",
            "1",
            "--warmup",
            "0",
            "--scale",
            "0.05",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert stdio.returncode == 0, stdio.stderr
    sdata = json.loads(stdio.stdout)
    assert sdata["mode"] == "stdio"
    assert sdata["stdio"]["cold_start_ms"] > 0
    assert sdata["stdio"]["tool_count"] == 7
    assert sdata["stdio"]["rss_mb"] > 0
    assert "recall_common" in sdata["operations"]

    http = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--mode",
            "http",
            "--iterations",
            "1",
            "--warmup",
            "0",
            "--scale",
            "0.05",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert http.returncode == 0, http.stderr
    hdata = json.loads(http.stdout)
    assert hdata["http"]["tool_count"] == 7
    assert hdata["http"]["rss_mb"] > 0
    assert hdata["http"]["concurrent_12_wall_ms"] > 0
    assert "recall_common" in hdata["operations"]
