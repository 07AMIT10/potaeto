"""Sandboxed command execution using Bubblewrap namespaces.

Bubblewrap is the preferred sandbox: the command runs in fresh mount, PID,
IPC, UTS, and network namespaces with only the sandbox directory writable.
Some hosts, however, deny unprivileged user namespaces outright (for example a
kernel with ``kernel.unprivileged_userns_clone=0`` or a container seccomp
profile). There ``bwrap`` cannot even create a uid map, so no bwrap sandbox is
possible.

In that case the runner degrades in two steps:

1. ``setpriv --no-new-privs -- /bin/bash -c <command>`` in the sandbox
   directory with a sanitized environment, and
2. plain ``/bin/bash -c <command>`` when ``setpriv`` is unavailable.

Both fallbacks are still approval-gated (``requires_approval = True`` is set on
the tool), run with the working directory pinned to the sandbox directory, a
sanitized environment, and a hard timeout. They do **not** provide filesystem,
PID, or network namespaces. A command that needs those guarantees must not
assume them when ``sandboxed`` is not ``"bwrap"``; the result carries
``sandbox_warning`` so callers and the UI can surface the reduced isolation.

Sandbox capability is probed before the user command runs (a ``bwrap`` launch
of ``true``), so a genuine command failure is never retried and a user command
is never executed twice.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any

#: Maximum characters kept from stdout or stderr before truncation.
MAX_OUTPUT_LENGTH = 8192

#: Default timeout for command execution in seconds.
DEFAULT_TIMEOUT_SEC = 30

#: Upper bound for the bwrap capability probe; the probe only runs ``true``.
PROBE_TIMEOUT_SEC = 10

#: Markers bwrap emits when it cannot create the namespaces it was asked for.
#: These are setup failures: no user command has run at that point, so falling
#: back cannot duplicate side effects.
_NAMESPACE_SETUP_MARKERS = (
    "uid map",
    "gid map",
    "new namespace",
    "namespace",
    "unshare",
    "operation not permitted",
    "eperm",
    "permission denied",
    "no permissions",
)

#: Subset of setup failures caused specifically by network-namespace setup.
#: Such a host can still run the full sandbox with only the network shared.
_NETWORK_SETUP_MARKERS = (
    "rtm_newaddr",
    "loopback",
    "network namespace",
    "netns",
)

#: Fallback sandbox labels reported in the result payload.
SANDBOX_BWRAP = "bwrap"
SANDBOX_SETPRIV = "setpriv"
SANDBOX_NONE = "none"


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


def _bwrap_setup_error(stderr: str | None) -> str | None:
    """Return the bwrap setup-failure line, or None for a clean run.

    Only lines bwrap itself prefixes with ``bwrap:`` are considered. bwrap
    prints them while configuring namespaces, before it execs the command, so
    the message identifies a sandbox setup problem rather than user output.
    """
    for line in (stderr or "").splitlines():
        lowered = line.strip().lower()
        if lowered.startswith("bwrap:") and any(
            marker in lowered for marker in _NAMESPACE_SETUP_MARKERS
        ):
            return line.strip()
    return None


def _is_network_setup_error(error: str) -> bool:
    """True when bwrap failed only to bring up the network namespace."""
    lowered = error.lower()
    return any(marker in lowered for marker in _NETWORK_SETUP_MARKERS)


def _sanitized_env(sandbox_dir: str) -> dict[str, str]:
    """Minimal environment for host-fallback execution.

    The host's full environment is not passed through: it may contain API keys
    or orchestrator secrets that the approved command has no reason to read.
    ``HOME`` and ``TMPDIR`` point into the sandbox so throwaway files land
    there, and ``PATH`` keeps normal tools resolvable.
    """
    return {
        "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
        "HOME": sandbox_dir,
        "TMPDIR": sandbox_dir,
    }


def _result(
    proc: subprocess.CompletedProcess[str],
    *,
    sandboxed: str,
    sandbox_warning: str | None,
    network_isolated: bool,
) -> dict[str, Any]:
    return {
        "exit_code": proc.returncode,
        "stdout": (proc.stdout or "")[:MAX_OUTPUT_LENGTH],
        "stderr": (proc.stderr or "")[:MAX_OUTPUT_LENGTH],
        "timed_out": False,
        "sandboxed": sandboxed,
        "sandbox_warning": sandbox_warning,
        "network_isolated": network_isolated,
        # Backwards-compatible flag: bwrap ran, but without a network namespace.
        "network_fallback": sandboxed == SANDBOX_BWRAP and not network_isolated,
    }


def _exec(
    argv: list[str],
    timeout: int,
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, subprocess.TimeoutExpired | None]:
    """Run one argv, returning ``(proc, None)`` or ``(None, timeout)``."""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env=env,
        )
        return proc, None
    except subprocess.TimeoutExpired as exc:
        return None, exc


def _probe_bwrap(
    bwrap_path: str,
    sandbox_dir: str,
    timeout: int,
    *,
    share_net: bool,
) -> tuple[bool, str | None]:
    """Check whether bwrap can build this sandbox, without running user code.

    Returns ``(ok, setup_error)``. The probe executes ``true`` inside the
    sandbox, so a failed probe has no user-visible side effects and the user
    command is only ever launched once, after the sandbox mode is known.
    """
    probe_argv = _bwrap_command(bwrap_path, sandbox_dir, "true", share_net=share_net)
    proc, _ = _exec(probe_argv, max(1, min(timeout, PROBE_TIMEOUT_SEC)))
    if proc is not None and proc.returncode == 0:
        return True, None
    if proc is None:
        return False, "bwrap: sandbox probe timed out"
    error = _bwrap_setup_error(proc.stderr)
    if error is None:
        detail = (proc.stderr or proc.stdout or "").strip()
        error = f"bwrap: sandbox probe failed with exit code {proc.returncode}"
        if detail:
            error = f"{error}: {detail.splitlines()[0]}"
    return False, error


def _fallback_argv(command: str) -> tuple[list[str], str]:
    """Return the best available non-bwrap argv and its sandbox label."""
    setpriv_path = shutil.which("setpriv")
    if setpriv_path:
        # --no-new-privs blocks setuid/setgid escalation, so the command cannot
        # gain privileges even if it reaches a setuid binary on the host.
        return (
            [setpriv_path, "--no-new-privs", "--", "/bin/bash", "-c", command],
            SANDBOX_SETPRIV,
        )
    return ["/bin/bash", "-c", command], SANDBOX_NONE


def _fallback_warning(sandboxed: str, setup_error: str | None) -> str:
    reason = setup_error or "bubblewrap is unavailable"
    if sandboxed == SANDBOX_SETPRIV:
        return (
            f"{reason}; bwrap sandbox unavailable, ran under setpriv "
            "--no-new-privs without filesystem, PID, or network isolation"
        )
    return (
        f"{reason}; bwrap sandbox unavailable and setpriv is not installed, "
        "ran directly with no sandbox or privilege isolation"
    )


def _timeout_result(
    exc: subprocess.TimeoutExpired,
    timeout: int,
    *,
    sandboxed: str,
    sandbox_warning: str | None,
    network_isolated: bool,
) -> dict[str, Any]:
    stdout_str = exc.stdout if isinstance(exc.stdout, str) else ""
    return {
        "exit_code": -1,
        "stdout": stdout_str[:MAX_OUTPUT_LENGTH],
        "stderr": f"Command timed out after {timeout} seconds",
        "timed_out": True,
        "sandboxed": sandboxed,
        "sandbox_warning": sandbox_warning,
        "network_isolated": network_isolated,
        "network_fallback": sandboxed == SANDBOX_BWRAP and not network_isolated,
    }


def _run_bwrap(
    bwrap_path: str,
    sandbox_dir: str,
    command: str,
    timeout: int,
    *,
    share_net: bool,
) -> dict[str, Any]:
    """Run the command in bwrap, resolving timeouts into a result payload."""
    argv = _bwrap_command(bwrap_path, sandbox_dir, command, share_net=share_net)
    proc, timeout_exc = _exec(argv, timeout)
    if timeout_exc is not None:
        return _timeout_result(
            timeout_exc,
            timeout,
            sandboxed=SANDBOX_BWRAP,
            sandbox_warning=None,
            network_isolated=not share_net,
        )
    assert proc is not None
    return _result(
        proc,
        sandboxed=SANDBOX_BWRAP,
        sandbox_warning=None,
        network_isolated=not share_net,
    )


def run_sandboxed_command(
    command: str,
    sandbox_dir: str,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute a shell command, preferring an isolated Bubblewrap sandbox.

    Arguments:
        command: Bash command line to execute.
        sandbox_dir: Host directory used as the working directory, mounted
            read-write as /workspace when bwrap is available.
        timeout: Execution timeout in seconds.

    Returns:
        Dictionary with exit_code, stdout, stderr, timed_out, sandboxed,
        sandbox_warning, network_isolated, and network_fallback.

        ``sandboxed`` is ``"bwrap"`` (full namespace isolation),
        ``"setpriv"`` (bwrap unusable; no-new-privs but host filesystem and
        network visible), or ``"none"`` (both unavailable). ``sandbox_warning``
        explains the reduced isolation and is None only for bwrap.

    Raises:
        RuntimeError: If the bwrap binary is not installed. A missing bwrap is a
            packaging error; hosts that merely block user namespaces fall back.
    """
    bwrap_path = shutil.which("bwrap") or "/usr/bin/bwrap"
    if not os.path.exists(bwrap_path):
        raise RuntimeError("bwrap binary not available on host system")

    os.makedirs(sandbox_dir, exist_ok=True)
    # Resolve symlinks so the bwrap bind source and the fallback cwd are the
    # same physical directory the command sees.
    sandbox_dir = os.path.realpath(sandbox_dir)

    # Probe before running user code: bwrap setup failures are then discovered
    # without executing the command, so a genuine command failure is never
    # mistaken for a sandbox failure and the command never runs twice.
    bwrap_ok, setup_error = _probe_bwrap(
        bwrap_path, sandbox_dir, timeout, share_net=False
    )
    if bwrap_ok:
        return _run_bwrap(
            bwrap_path, sandbox_dir, command, timeout, share_net=False
        )

    # Some hosts allow the namespaces but deny CAP_NET_ADMIN for loopback.
    # Retry the probe with only the network shared before abandoning bwrap.
    if setup_error and _is_network_setup_error(setup_error):
        shared_ok, shared_error = _probe_bwrap(
            bwrap_path, sandbox_dir, timeout, share_net=True
        )
        if shared_ok:
            return _run_bwrap(
                bwrap_path, sandbox_dir, command, timeout, share_net=True
            )
        setup_error = shared_error or setup_error

    argv, sandboxed = _fallback_argv(command)
    warning = _fallback_warning(sandboxed, setup_error)
    proc, timeout_exc = _exec(
        argv,
        timeout,
        cwd=sandbox_dir,
        env=_sanitized_env(sandbox_dir),
    )
    if timeout_exc is not None:
        return _timeout_result(
            timeout_exc,
            timeout,
            sandboxed=sandboxed,
            sandbox_warning=warning,
            network_isolated=False,
        )
    assert proc is not None
    return _result(
        proc,
        sandboxed=sandboxed,
        sandbox_warning=warning,
        network_isolated=False,
    )


def run_command(
    command: str,
    sandbox_dir: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Execute command in sandbox defaulting to POTAETO_SANDBOX_DIR."""
    resolved_dir = sandbox_dir or os.environ.get("POTAETO_SANDBOX_DIR", "data/sandbox")
    return run_sandboxed_command(command, sandbox_dir=resolved_dir, timeout=timeout)


run_command.requires_approval = True  # type: ignore[attr-defined]
