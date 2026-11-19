"""Sandboxed command execution using Bubblewrap namespaces."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

#: Maximum characters kept from stdout or stderr before truncation.
MAX_OUTPUT_LENGTH = 8192

#: Default timeout for command execution in seconds.
DEFAULT_TIMEOUT_SEC = 30

#: bwrap prints these when it cannot configure the new network namespace's
#: loopback interface. Some hosts deny CAP_NET_ADMIN inside the namespace, which
#: makes ``--unshare-all`` unusable even though every other namespace works.
_NETWORK_SETUP_MARKERS = (
    "rtm_newaddr",
    "loopback",
    "operation not permitted",
    "eperm",
)


def _bwrap_command(
    bwrap_path: str,
    sandbox_dir: str,
    command: str,
    *,
    share_net: bool = False,
) -> list[str]:
    """Build the bwrap argv; ``share_net`` keeps every isolation except network."""
    cmd = [bwrap_path, "--unshare-all"]
    # ``--share-net`` after ``--unshare-all`` clears only the network namespace,
    # preserving the mount/PID/IPC/UTS isolation that makes the sandbox useful.
    if share_net:
        cmd.append("--share-net")
    cmd.extend(
        [
            "--uid",
            "1000",
            "--gid",
            "1000",
            "--new-session",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--ro-bind",
            "/usr",
            "/usr",
        ]
    )

    for path in ["/lib", "/lib64", "/bin"]:
        if os.path.exists(path):
            cmd.extend(["--ro-bind", path, path])

    cmd.extend(
        [
            "--dir",
            "/workspace",
            "--chdir",
            "/workspace",
            "--bind",
            os.path.abspath(sandbox_dir),
            "/workspace",
            "/bin/bash",
            "-c",
            command,
        ]
    )
    return cmd


def _needs_shared_network(proc: subprocess.CompletedProcess[str]) -> bool:
    """True when bwrap itself failed to configure the network namespace.

    Only a line emitted by bwrap is considered, so a failing user command whose
    stderr merely mentions "operation not permitted" is never executed twice.
    The setup failure happens before bwrap execs the command, so retrying cannot
    duplicate user-visible side effects.
    """
    if proc.returncode == 0:
        return False
    for line in (proc.stderr or "").splitlines():
        lowered = line.strip().lower()
        if lowered.startswith("bwrap:") and any(
            marker in lowered for marker in _NETWORK_SETUP_MARKERS
        ):
            return True
    return False


def _result(
    proc: subprocess.CompletedProcess[str],
    *,
    network_isolated: bool,
    network_fallback: bool,
) -> dict[str, Any]:
    return {
        "exit_code": proc.returncode,
        "stdout": (proc.stdout or "")[:MAX_OUTPUT_LENGTH],
        "stderr": (proc.stderr or "")[:MAX_OUTPUT_LENGTH],
        "timed_out": False,
        "network_isolated": network_isolated,
        "network_fallback": network_fallback,
    }


def _run(bwrap_cmd: list[str], timeout: int):
    """Run one bwrap argv, returning ``(proc, None)`` or ``(None, timeout)``."""
    try:
        proc = subprocess.run(
            bwrap_cmd,
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout,
        )
        return proc, None
    except subprocess.TimeoutExpired as exc:
        return None, exc


def _timeout_result(
    exc: subprocess.TimeoutExpired,
    timeout: int,
    *,
    network_isolated: bool,
    network_fallback: bool,
) -> dict[str, Any]:
    stdout_str = exc.stdout if isinstance(exc.stdout, str) else ""
    return {
        "exit_code": -1,
        "stdout": stdout_str[:MAX_OUTPUT_LENGTH],
        "stderr": f"Command timed out after {timeout} seconds",
        "timed_out": True,
        "network_isolated": network_isolated,
        "network_fallback": network_fallback,
    }


def run_sandboxed_command(
    command: str,
    sandbox_dir: str,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute a shell command inside an isolated Bubblewrap sandbox.

    Arguments:
        command: Bash command line to execute.
        sandbox_dir: Host directory mounted read-write as /workspace.
        timeout: Execution timeout in seconds.

    Returns:
        Dictionary with exit_code, stdout, stderr, timed_out, and network
        isolation status. ``network_isolated`` is False only when the command
        had to share the host network namespace because bwrap could not bring up
        loopback in a new one.

    Raises:
        RuntimeError: If bwrap binary is not available.
    """
    bwrap_path = shutil.which("bwrap") or "/usr/bin/bwrap"
    if not os.path.exists(bwrap_path):
        raise RuntimeError("bwrap binary not available on host system")

    os.makedirs(sandbox_dir, exist_ok=True)

    isolated_cmd = _bwrap_command(bwrap_path, sandbox_dir, command)
    proc, timeout_exc = _run(isolated_cmd, timeout)
    if timeout_exc is not None:
        return _timeout_result(
            timeout_exc,
            timeout,
            network_isolated=True,
            network_fallback=False,
        )
    assert proc is not None
    result = _result(proc, network_isolated=True, network_fallback=False)

    if not _needs_shared_network(proc):
        return result

    # Retry once with the host network namespace. The mount, PID, IPC, and UTS
    # namespaces stay isolated, the read-only binds are unchanged, and the
    # approval gate still lives on the tool. Only network isolation is lost,
    # and the result says so instead of pretending the sandbox was complete.
    fallback_cmd = _bwrap_command(bwrap_path, sandbox_dir, command, share_net=True)
    proc, timeout_exc = _run(fallback_cmd, timeout)
    if timeout_exc is not None:
        return _timeout_result(
            timeout_exc,
            timeout,
            network_isolated=False,
            network_fallback=True,
        )
    assert proc is not None
    return _result(proc, network_isolated=False, network_fallback=True)


def run_command(
    command: str,
    sandbox_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute command in sandbox defaulting to POTAETO_SANDBOX_DIR."""
    resolved_dir = sandbox_dir or os.environ.get("POTAETO_SANDBOX_DIR", "data/sandbox")
    return run_sandboxed_command(command, sandbox_dir=resolved_dir, timeout=timeout)


run_command.requires_approval = True  # type: ignore[attr-defined]
