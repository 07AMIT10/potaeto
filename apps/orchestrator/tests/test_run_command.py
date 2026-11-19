"""Tests for sandboxed command runner using bubblewrap and its fallbacks."""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest
from app.tools.run_command import (
    MAX_OUTPUT_LENGTH,
    run_command,
    run_sandboxed_command,
)

_BWRAP_UID_MAP_ERROR = "bwrap: setting up uid map: Permission denied\n"
_BWRAP_LOOPBACK_ERROR = (
    "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\n"
)


def _require_bwrap(result: dict) -> None:
    """Skip isolation assertions on hosts where bwrap cannot build a sandbox."""
    if result.get("sandboxed") != "bwrap":
        pytest.skip(f"bwrap sandbox unavailable on this host: {result.get('sandbox_warning')}")


def _fake_binaries(monkeypatch, tmp_path, *, setpriv: bool = True) -> tuple[str, str | None]:
    """Point tool lookup at fake executables so tests are host independent."""
    bwrap_path = tmp_path / "bwrap"
    bwrap_path.write_text("#!/bin/sh\n")
    setpriv_path: str | None = None
    if setpriv:
        candidate = tmp_path / "setpriv"
        candidate.write_text("#!/bin/sh\n")
        setpriv_path = str(candidate)

    mapping = {"bwrap": str(bwrap_path), "setpriv": setpriv_path}
    monkeypatch.setattr(shutil, "which", lambda name: mapping.get(name))
    return str(bwrap_path), setpriv_path


def test_run_command_workspace(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    sandbox_dir.mkdir()

    res = run_sandboxed_command("echo 'hello sandbox'", sandbox_dir=str(sandbox_dir))
    assert res["exit_code"] == 0
    assert "hello sandbox" in res["stdout"]
    assert res["sandboxed"] in ("bwrap", "setpriv", "none")


def test_run_command_filesystem_isolation(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    sandbox_dir.mkdir()

    probe = run_sandboxed_command("true", sandbox_dir=str(sandbox_dir))
    _require_bwrap(probe)

    # 1. Filesystem isolation: cannot write outside workspace
    res_outside = run_sandboxed_command(
        "touch /etc/hacked.txt", sandbox_dir=str(sandbox_dir)
    )
    assert res_outside["exit_code"] != 0

    # 2. Write to /usr fails (read-only)
    res_usr = run_sandboxed_command(
        "touch /usr/forbidden.txt", sandbox_dir=str(sandbox_dir)
    )
    assert res_usr["exit_code"] != 0


def test_run_command_network_isolation(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    sandbox_dir.mkdir()

    probe = run_sandboxed_command("true", sandbox_dir=str(sandbox_dir))
    _require_bwrap(probe)

    # Sockets cannot connect to external addresses due to --unshare-all
    res_socket = run_sandboxed_command(
        "python3 -c \"import socket; s = socket.socket(); s.connect(('192.0.2.1', 80))\"",
        sandbox_dir=str(sandbox_dir),
    )
    assert res_socket["exit_code"] != 0

    # Ping cannot create raw socket or reach external network
    res_ping = run_sandboxed_command(
        "ping -c 1 192.0.2.1", sandbox_dir=str(sandbox_dir)
    )
    assert res_ping["exit_code"] != 0


def test_run_command_file_persistence(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command(
        "echo 'persisted content' > test.txt", sandbox_dir=str(sandbox_dir)
    )
    assert res["exit_code"] == 0
    persisted = sandbox_dir / "test.txt"
    assert persisted.exists()
    assert persisted.read_text().strip() == "persisted content"


def test_run_command_timeout(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command("sleep 5", sandbox_dir=str(sandbox_dir), timeout=1)
    assert res["exit_code"] == -1
    assert res["timed_out"] is True
    assert "timed out after 1 seconds" in res["stderr"]
    assert res["sandboxed"] in ("bwrap", "setpriv", "none")


def test_run_command_output_truncation(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command(
        "python3 -c \"print('A' * 10000)\"", sandbox_dir=str(sandbox_dir)
    )
    assert res["exit_code"] == 0
    assert len(res["stdout"]) == MAX_OUTPUT_LENGTH
    assert res["timed_out"] is False


def test_run_command_stderr_truncation(tmp_path):
    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command(
        "python3 -c \"import sys; sys.stderr.write('E' * 10000)\"",
        sandbox_dir=str(sandbox_dir),
    )
    assert res["exit_code"] == 0
    assert len(res["stderr"]) == MAX_OUTPUT_LENGTH


def test_bwrap_uid_map_failure_falls_back_to_setpriv(tmp_path, monkeypatch):
    """A host that blocks user namespaces still runs the approved command."""
    _, setpriv_path = _fake_binaries(monkeypatch, tmp_path)
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        if os.path.basename(cmd[0]) == "bwrap":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_BWRAP_UID_MAP_ERROR
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="via-setpriv\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("POTAETO_SECRET_TOKEN", "do-not-leak")

    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command("pwd", sandbox_dir=str(sandbox_dir))

    assert res["exit_code"] == 0
    assert res["stdout"] == "via-setpriv\n"
    assert res["sandboxed"] == "setpriv"
    assert res["network_isolated"] is False
    assert res["network_fallback"] is False
    assert res["sandbox_warning"] is not None
    assert "uid map" in res["sandbox_warning"]
    assert "--no-new-privs" in res["sandbox_warning"]

    # One probe (which never runs user code) plus exactly one command run.
    assert len(calls) == 2
    probe_argv, probe_kwargs = calls[0]
    assert os.path.basename(probe_argv[0]) == "bwrap"
    assert probe_kwargs.get("cwd") is None
    fallback_argv, fallback_kwargs = calls[1]
    assert fallback_argv == [
        setpriv_path,
        "--no-new-privs",
        "--",
        "/bin/bash",
        "-c",
        "pwd",
    ]
    assert fallback_kwargs["cwd"] == os.path.realpath(str(sandbox_dir))
    env = fallback_kwargs["env"]
    assert set(env) == {"PATH", "HOME", "TMPDIR"}
    assert env["HOME"] == os.path.realpath(str(sandbox_dir))
    assert env["TMPDIR"] == os.path.realpath(str(sandbox_dir))
    assert "POTAETO_SECRET_TOKEN" not in env
    assert getattr(run_command, "requires_approval", False) is True


def test_bwrap_failure_without_setpriv_runs_plain_bash(tmp_path, monkeypatch):
    _fake_binaries(monkeypatch, tmp_path, setpriv=False)
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if os.path.basename(cmd[0]) == "bwrap":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_BWRAP_UID_MAP_ERROR
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="plain\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command("echo plain", sandbox_dir=str(sandbox_dir))

    assert res["exit_code"] == 0
    assert res["sandboxed"] == "none"
    assert res["sandbox_warning"] is not None
    assert "setpriv is not installed" in res["sandbox_warning"]
    assert len(calls) == 2
    assert calls[1] == ["/bin/bash", "-c", "echo plain"]


def test_user_command_failure_is_not_retried(tmp_path, monkeypatch):
    """A genuinely failing command runs once and is never re-executed."""
    _fake_binaries(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            # Sandbox probe succeeds: bwrap is usable on this host.
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        # User command fails and even prints a bwrap-looking line.
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr="bash: nope: command not found\nbwrap: operation not permitted\n",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = run_sandboxed_command("nope", sandbox_dir=str(tmp_path / "sandbox"))

    assert res["exit_code"] == 1
    assert res["sandboxed"] == "bwrap"
    assert res["sandbox_warning"] is None
    assert res["network_isolated"] is True
    assert res["network_fallback"] is False
    assert "command not found" in res["stderr"]
    # Exactly one probe and one command run: no retry, no fallback.
    assert len(calls) == 2
    assert all(os.path.basename(cmd[0]) == "bwrap" for cmd in calls)


def test_fallback_timeout_is_reported(tmp_path, monkeypatch):
    _fake_binaries(monkeypatch, tmp_path)

    def fake_run(cmd, **kwargs):
        if os.path.basename(cmd[0]) == "bwrap":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_BWRAP_UID_MAP_ERROR
            )
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1), output="partial")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = run_sandboxed_command(
        "sleep 60", sandbox_dir=str(tmp_path / "sandbox"), timeout=1
    )

    assert res["exit_code"] == -1
    assert res["timed_out"] is True
    assert res["sandboxed"] == "setpriv"
    assert res["sandbox_warning"] is not None
    assert "timed out after 1 seconds" in res["stderr"]


def test_bwrap_loopback_failure_still_uses_bwrap_with_shared_net(
    tmp_path, monkeypatch
):
    """A host that cannot bring up netns loopback keeps the fs/PID sandbox."""
    _, setpriv_path = _fake_binaries(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_BWRAP_LOOPBACK_ERROR
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="shared-net\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = run_sandboxed_command("pwd", sandbox_dir=str(tmp_path / "sandbox"))

    assert res["exit_code"] == 0
    assert res["stdout"] == "shared-net\n"
    assert res["sandboxed"] == "bwrap"
    assert res["sandbox_warning"] is None
    assert res["network_isolated"] is False
    assert res["network_fallback"] is True
    # Probe isolated, probe share-net, then the single command run.
    assert len(calls) == 3
    assert "--share-net" not in calls[0]
    assert calls[1].index("--share-net") == calls[1].index("--unshare-all") + 1
    assert "--share-net" in calls[2]
    assert setpriv_path is not None  # setpriv is never needed here
    assert all(os.path.basename(cmd[0]) == "bwrap" for cmd in calls)


def test_real_pwd_via_fallback_on_this_host(tmp_path, monkeypatch):
    """With bwrap unusable, a real ``pwd`` still runs in the sandbox directory."""
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        pytest.skip("setpriv is not installed")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if os.path.basename(cmd[0]) == "bwrap":
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=_BWRAP_UID_MAP_ERROR
            )
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    sandbox_dir = tmp_path / "sandbox"
    res = run_sandboxed_command("pwd", sandbox_dir=str(sandbox_dir))

    assert res["exit_code"] == 0
    assert res["sandboxed"] == "setpriv"
    assert res["stdout"].strip() == os.path.realpath(str(sandbox_dir))
    assert "uid map" in res["sandbox_warning"]


def test_run_command_missing_bwrap(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)
    monkeypatch.setattr(
        "os.path.exists",
        lambda path: "bwrap" not in str(path),
    )
    with pytest.raises(RuntimeError, match="bwrap binary not available"):
        run_sandboxed_command("echo test", sandbox_dir=str(tmp_path))


def test_run_command_default_dir(tmp_path, monkeypatch):
    custom_sandbox = tmp_path / "custom_env_sandbox"
    monkeypatch.setenv("POTAETO_SANDBOX_DIR", str(custom_sandbox))
    res = run_command("echo 'env default' > env.txt")
    assert res["exit_code"] == 0
    assert (custom_sandbox / "env.txt").read_text().strip() == "env default"
    assert res["sandboxed"] in ("bwrap", "setpriv", "none")
    assert getattr(run_command, "requires_approval", False) is True
