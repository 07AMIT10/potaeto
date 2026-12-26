"""Invariant and behavior tests for deploy/mcp templates and operator scripts."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_DIR = REPO_ROOT / "deploy" / "mcp"
UNIT_PATH = DEPLOY_DIR / "potaeto-mcp@.service"
STDIO_PATH = DEPLOY_DIR / "run-stdio.sh"
ROLLOUT_PATH = DEPLOY_DIR / "rollout.sh"
README_PATH = DEPLOY_DIR / "README.md"

TOKEN_SENTINEL = "unit-test-token-sentinel-12345"


def _read(path: Path) -> str:
    assert path.is_file(), f"missing required deploy artifact: {path}"
    return path.read_text(encoding="utf-8")


def _assert_pii_safe(text: str) -> None:
    """Deploy artifacts must not contain disallowed PII/secrets or public binds."""
    assert "0.0.0.0" not in text
    assert ":8080" not in text

    homes = set(re.findall(r"/home/([A-Za-z0-9._-]+)", text))
    assert homes <= {"operator", "user", "example", "potaeto", "runner"}

    ips = set(re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", text))
    assert ips <= {"127.0.0.1"}

    assert not re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", text)
    for pattern in (
        r"oc_sk_[A-Za-z0-9]{20,}",
        r"\bsk-[A-Za-z0-9]{20,}",
        r"\bghp_[A-Za-z0-9]{20,}",
        r"\bgithub_pat_[A-Za-z0-9_]{20,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
        r"\bAIza[0-9A-Za-z_-]{35}\b",
    ):
        assert not re.search(pattern, text), f"secret-like value in deploy artifact: {pattern}"


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _make_release(tmp_path: Path, name: str) -> Path:
    release = tmp_path / "potaeto-mcp" / "releases" / name
    (release / "app").mkdir(parents=True, exist_ok=True)
    (release / "app" / "__init__.py").write_text("", encoding="utf-8")
    return release


def _make_rollout_env(tmp_path: Path) -> tuple[Path, dict[str, str], Path, Path]:
    base = tmp_path / "potaeto-mcp"
    base.mkdir()
    instances = base / "instances"
    instances.mkdir()

    logs = tmp_path / "logs"
    logs.mkdir()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    systemctl_log = logs / "systemctl.log"
    curl_log = logs / "curl.log"

    fake_systemctl = fakebin / "systemctl"
    _write_executable(
        fake_systemctl,
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n'
        'exit "${SYSTEMCTL_EXIT:-0}"\n',
    )
    fake_curl = fakebin / "curl"
    _write_executable(
        fake_curl,
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$CURL_LOG"\n'
        'mode="${CURL_MODE:-ok}"\n'
        'if [[ "$mode" == "fail" ]]; then exit 7; fi\n'
        'if [[ "$mode" == "error-json" ]]; then\n'
        '  printf \'%s\\n\' \'{"status":"error","role":"blue"}\'\n'
        "  exit 0\n"
        "fi\n"
        'role="${CURL_ROLE:-blue}"\n'
        'printf \'{"status":"ok","role":"%s","db_ok":true}\\n\' "$role"\n',
    )

    env = os.environ.copy()
    for key in (
        "POTAETO_MCP_ROLE",
        "POTAETO_MCP_BASE",
        "POTAETO_MCP_DATA",
        "POTAETO_DB_PATH",
        "POTAETO_TELEMETRY_DB_PATH",
        "POTAETO_HOST_DB_PATH",
        "POTAETO_PAPERS_DB_PATH",
        "POTAETO_MCP_PORT",
    ):
        env.pop(key, None)
    env.update(
        {
            "SYSTEMCTL": str(fake_systemctl),
            "CURL": str(fake_curl),
            "SYSTEMCTL_LOG": str(systemctl_log),
            "CURL_LOG": str(curl_log),
            "HEALTH_TIMEOUT": "0",
            "HEALTH_INTERVAL": "1",
            "CURL_MODE": "ok",
        }
    )
    return base, env, systemctl_log, curl_log


def _write_instance_env(base: Path, role: str, port: int | None, marker: Path) -> Path:
    lines = [
        f"POTAETO_MCP_ROLE={role}",
        "POTAETO_MCP_HOST=127.0.0.1",
    ]
    if port is not None:
        lines.append(f"POTAETO_MCP_PORT={port}")
    lines += [
        f"POTAETO_MCP_TOKEN={TOKEN_SENTINEL}",
        f"POTAETO_MCP_EXTRA=$(touch {marker})",
        "POTAETO_MCP_ALLOWED_ORIGINS=",
    ]
    path = base / "instances" / f"{role}.env"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _run_rollout(
    base: Path,
    env: dict[str, str],
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = env.copy()
    if args and args[0] in ("blue", "red"):
        run_env["CURL_ROLE"] = args[0]
    if extra_env:
        run_env.update(extra_env)
    return subprocess.run(
        ["bash", str(ROLLOUT_PATH), *args, "--base", str(base)],
        env=run_env,
        capture_output=True,
        text=True,
    )


def _log_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _restart_line(role: str) -> str:
    return f"--user restart potaeto-mcp@{role}.service"


def _active_line(role: str) -> str:
    return f"--user is-active --quiet potaeto-mcp@{role}.service"


def _rollout_calls(log: list[str]) -> list[str]:
    return [line for line in log if "restart" in line or "is-active" in line]


def _make_stdio_base(tmp_path: Path) -> tuple[Path, Path, Path]:
    base = tmp_path / "potaeto-mcp"
    data = tmp_path / "data"
    (base / "blue").mkdir(parents=True)
    (base / "red").mkdir(parents=True)
    capture = tmp_path / "capture.txt"
    fake_python = base / "venv" / "bin" / "python"
    _write_executable(
        fake_python,
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "{\n"
        '  printf "role=%s\\n" "${POTAETO_MCP_ROLE:-}"\n'
        '  printf "db=%s\\n" "${POTAETO_DB_PATH:-}"\n'
        '  printf "telemetry=%s\\n" "${POTAETO_TELEMETRY_DB_PATH:-}"\n'
        '  printf "host=%s\\n" "${POTAETO_HOST_DB_PATH:-}"\n'
        '  printf "papers=%s\\n" "${POTAETO_PAPERS_DB_PATH:-}"\n'
        '  printf "pyc=%s\\n" "${PYTHONDONTWRITEBYTECODE:-}"\n'
        '  printf "unbuf=%s\\n" "${PYTHONUNBUFFERED:-}"\n'
        '  printf "args=%s\\n" "$*"\n'
        '  printf "cwd=%s\\n" "$PWD"\n'
        '} > "$CAPTURE_FILE"\n',
    )
    return base, data, capture


def _run_stdio_wrapper(
    base: Path,
    data: Path,
    capture: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("POTAETO_") or key in {
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONUNBUFFERED",
        }:
            env.pop(key, None)
    env.update(
        {
            "POTAETO_MCP_BASE": str(base),
            "POTAETO_MCP_DATA": str(data),
            "CAPTURE_FILE": str(capture),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(STDIO_PATH)],
        env=env,
        capture_output=True,
        text=True,
    )


def _parse_capture(capture: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in capture.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


@pytest.mark.parametrize("path", [STDIO_PATH, ROLLOUT_PATH])
def test_scripts_exist_are_executable_and_parse(path: Path) -> None:
    assert path.is_file(), f"missing required script: {path}"
    assert os.access(path, os.X_OK), f"script must be executable: {path}"
    assert _read(path).startswith("#!/usr/bin/env bash\n")
    result = subprocess.run(
        ["bash", "-n", str(path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_required_deploy_artifacts_exist() -> None:
    for path in (UNIT_PATH, STDIO_PATH, ROLLOUT_PATH, README_PATH):
        assert path.is_file(), f"missing required deploy artifact: {path}"


def test_systemd_unit_invariants() -> None:
    unit = _read(UNIT_PATH)
    for expected in (
        "Description=Potaeto MCP (%i, loopback only)",
        "After=network-online.target",
        "Wants=network-online.target",
        "WorkingDirectory=%h/potaeto-mcp/%i",
        "EnvironmentFile=%h/potaeto-mcp/instances/%i.env",
        "Environment=PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1",
        "ExecStart=%h/potaeto-mcp/venv/bin/python -m app.modules.mcp.http",
        "Restart=on-failure",
        "RestartSec=3",
        "MemoryMax=256M",
        "CPUQuota=100%",
        "Nice=10",
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        "InaccessiblePaths=%h/.ssh %h/potaeto-mcp/instances",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "UMask=0077",
        "[Install]",
        "WantedBy=default.target",
    ):
        assert expected in unit, f"unit missing: {expected}"

    assert "0.0.0.0" not in unit
    assert ":8080" not in unit
    assert "POTAETO_MCP_TOKEN" not in unit
    _assert_pii_safe(unit)


def test_run_stdio_static_invariants() -> None:
    script = _read(STDIO_PATH)
    for expected in (
        "set -euo pipefail",
        'ROLE="blue"',
        'SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"',
        'BASE="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"',
        'DATA="$HOME/potaeto/data"',
        'unset "$var"',
        'export POTAETO_MCP_ROLE="$ROLE"',
        'export POTAETO_DB_PATH="$DATA/potaeto.db"',
        'export POTAETO_TELEMETRY_DB_PATH="$DATA/telemetry.db"',
        'export POTAETO_HOST_DB_PATH="$DATA/host.db"',
        'export POTAETO_PAPERS_DB_PATH="$DATA/papers/papers.db"',
        "export PYTHONDONTWRITEBYTECODE=1",
        "export PYTHONUNBUFFERED=1",
        'cd "$BASE/$ROLE"',
        'exec "$BASE/venv/bin/python" -m app.modules.mcp.stdio',
    ):
        assert expected in script, f"run-stdio.sh missing: {expected}"
    assert "POTAETO_MCP_ROLE:-" not in script
    assert "POTAETO_MCP_BASE:-" not in script
    assert "POTAETO_MCP_DATA:-" not in script
    _assert_pii_safe(script)


def _install_stdio_wrapper(base: Path) -> Path:
    target = base / "bin" / "run-stdio.sh"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_read(STDIO_PATH), encoding="utf-8")
    target.chmod(0o755)
    return target


def _run_stdio_wrapper(
    base: Path,
    data: Path,
    capture: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    wrapper = base / "bin" / "run-stdio.sh"
    if not wrapper.exists():
        _install_stdio_wrapper(base)
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("POTAETO_") or key in {
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONUNBUFFERED",
        }:
            env.pop(key, None)
    home = base.parent / "home"
    (home / "potaeto" / "data").mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "CAPTURE_FILE": str(capture),
        }
    )
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(wrapper)],
        env=env,
        capture_output=True,
        text=True,
    )


def _parse_capture(capture: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in capture.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


def test_run_stdio_defaults_fixed_paths_and_keeps_stdout_clean(tmp_path: Path) -> None:
    base, data, capture = _make_stdio_base(tmp_path)
    result = _run_stdio_wrapper(base, data, capture)

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    values = _parse_capture(capture)
    home_data = base.parent / "home" / "potaeto" / "data"
    assert values["role"] == "blue"
    assert values["db"] == f"{home_data}/potaeto.db"
    assert values["telemetry"] == f"{home_data}/telemetry.db"
    assert values["host"] == f"{home_data}/host.db"
    assert values["papers"] == f"{home_data}/papers/papers.db"
    assert values["pyc"] == "1"
    assert values["unbuf"] == "1"
    assert values["args"] == "-m app.modules.mcp.stdio"
    assert Path(values["cwd"]).resolve() == (base / "blue").resolve()


def test_run_stdio_ignores_caller_env_overrides(tmp_path: Path) -> None:
    base, data, capture = _make_stdio_base(tmp_path)
    custom_db = tmp_path / "custom.db"
    result = _run_stdio_wrapper(
        base,
        data,
        capture,
        extra_env={
            "POTAETO_MCP_ROLE": "red",
            "POTAETO_DB_PATH": str(custom_db),
            "POTAETO_MCP_BASE": str(tmp_path / "evil"),
            "POTAETO_MCP_DATA": str(tmp_path / "evil-data"),
        },
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    values = _parse_capture(capture)
    assert values["role"] == "blue"
    assert values["db"].endswith("/home/potaeto/data/potaeto.db")
    assert values["db"] != str(custom_db)
    assert Path(values["cwd"]).resolve() == (base / "blue").resolve()


def test_run_stdio_errors_go_to_stderr_when_release_missing(tmp_path: Path) -> None:
    base, data, capture = _make_stdio_base(tmp_path)
    (base / "blue").rmdir()
    result = _run_stdio_wrapper(base, data, capture)

    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr.strip()
    assert not capture.exists()


def test_rollout_static_invariants() -> None:
    script = _read(ROLLOUT_PATH)
    assert "set -euo pipefail" in script
    assert "mv -Tf --" in script
    assert 'SYSTEMCTL="${SYSTEMCTL:-systemctl}"' in script
    assert 'CURL="${CURL:-curl}"' in script
    assert "--user" in script
    assert "http://127.0.0.1:" in script
    assert "--rollback" in script
    assert "--skip-health" in script
    assert "POTAETO_MCP_TOKEN" not in script
    assert "POTAETO_MCP_ALLOWED_ORIGINS" not in script
    _assert_pii_safe(script)


def test_rollout_switches_symlink_restarts_and_health_checks(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "red", port=18021, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    (base / "red").symlink_to(rel1.resolve())

    result = _run_rollout(base, env, "red", str(rel2))

    assert result.returncode == 0, result.stderr
    assert (base / "red").is_symlink()
    assert (base / "red").readlink() == rel2.resolve()
    assert (base / ".red.previous").is_symlink()
    assert (base / ".red.previous").readlink() == rel1.resolve()
    assert _rollout_calls(_log_lines(systemctl_log)) == [_restart_line("red"), _active_line("red")]

    curl_lines = _log_lines(curl_log)
    assert len(curl_lines) == 1
    assert "-fsS" in curl_lines[0]
    assert "--max-time 2" in curl_lines[0]
    assert "http://127.0.0.1:18021/healthz" in curl_lines[0]
    assert not marker.exists(), "rollout.sh must never source instance env files"
    assert TOKEN_SENTINEL not in result.stdout + result.stderr
    assert not list(base.glob(".red.new.*"))


def test_rollout_without_previous_symlink_records_no_previous(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, _ = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    release = _make_release(tmp_path, "rel-blue")

    result = _run_rollout(base, env, "blue", str(release))

    assert result.returncode == 0, result.stderr
    assert (base / "blue").readlink() == release.resolve()
    assert not (base / ".blue.previous").exists()
    assert not (base / ".blue.previous").is_symlink()
    assert _rollout_calls(_log_lines(systemctl_log)) == [_restart_line("blue"), _active_line("blue")]


@pytest.mark.parametrize(("role", "expected_port"), [("blue", "8020"), ("red", "8021")])
def test_rollout_uses_default_loopback_ports_when_env_port_missing(
    tmp_path: Path, role: str, expected_port: str
) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, _, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, role, port=None, marker=marker)
    release = _make_release(tmp_path, f"rel-{role}")

    result = _run_rollout(base, env, role, str(release))

    assert result.returncode == 0, result.stderr
    curl_lines = _log_lines(curl_log)
    assert len(curl_lines) == 1
    assert f"http://127.0.0.1:{expected_port}/healthz" in curl_lines[0]


def test_rollout_skip_health_skips_restart_probe_and_curl(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    release = _make_release(tmp_path, "rel-skip")

    result = _run_rollout(base, env, "blue", str(release), "--skip-health")

    assert result.returncode == 0, result.stderr
    assert (base / "blue").readlink() == release.resolve()
    assert _rollout_calls(_log_lines(systemctl_log)) == [_restart_line("blue"), _active_line("blue")]
    assert _log_lines(curl_log) == []


@pytest.mark.parametrize("curl_mode", ["fail", "error-json"])
def test_rollout_health_failure_restores_previous_symlink(
    tmp_path: Path, curl_mode: str
) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    (base / "blue").symlink_to(rel1.resolve())

    result = _run_rollout(
        base, env, "blue", str(rel2), extra_env={"CURL_MODE": curl_mode}
    )

    assert result.returncode == 1
    assert "health" in result.stderr.lower()
    assert (base / "blue").readlink() == rel1.resolve()
    assert not (base / ".blue.previous").exists()
    assert not (base / ".blue.previous").is_symlink()
    assert _rollout_calls(_log_lines(systemctl_log)) == [
        _restart_line("blue"),
        _active_line("blue"),
        _restart_line("blue"),
    ]
    assert len(_log_lines(curl_log)) >= 1
    assert TOKEN_SENTINEL not in result.stdout + result.stderr
    assert not marker.exists()
    assert not list(base.glob(".blue.new.*"))


def test_rollout_health_failure_without_previous_removes_symlink(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, _ = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    release = _make_release(tmp_path, "rel-fail")

    result = _run_rollout(
        base, env, "blue", str(release), extra_env={"CURL_MODE": "fail"}
    )

    assert result.returncode == 1
    assert not (base / "blue").exists()
    assert not (base / "blue").is_symlink()
    assert len(_rollout_calls(_log_lines(systemctl_log))) == 3


def test_rollout_rollback_switches_to_previous_and_checks_health(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "red", port=18021, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")

    first = _run_rollout(base, env, "red", str(rel1), "--skip-health")
    assert first.returncode == 0, first.stderr
    second = _run_rollout(base, env, "red", str(rel2))
    assert second.returncode == 0, second.stderr
    assert (base / ".red.previous").readlink() == rel1.resolve()

    before_systemctl = len(_log_lines(systemctl_log))
    before_curl = len(_log_lines(curl_log))
    result = _run_rollout(base, env, "red", "--rollback")

    assert result.returncode == 0, result.stderr
    assert (base / "red").readlink() == rel1.resolve()
    assert (base / ".red.previous").readlink() == rel2.resolve()
    new_systemctl = _rollout_calls(_log_lines(systemctl_log)[before_systemctl:])
    assert new_systemctl == [_restart_line("red"), _active_line("red")]
    new_curl = _log_lines(curl_log)[before_curl:]
    assert len(new_curl) == 1
    assert "http://127.0.0.1:18021/healthz" in new_curl[0]
    assert TOKEN_SENTINEL not in result.stdout + result.stderr
    assert not marker.exists()


def test_rollback_without_previous_fails_without_switching(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "red", port=18021, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    (base / "red").symlink_to(rel1.resolve())

    result = _run_rollout(base, env, "red", "--rollback")

    assert result.returncode != 0
    assert "previous" in result.stderr.lower()
    assert (base / "red").readlink() == rel1.resolve()
    assert _log_lines(systemctl_log) == []
    assert _log_lines(curl_log) == []


def test_rollback_health_failure_restores_current_release(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, _ = _make_rollout_env(tmp_path)
    _write_instance_env(base, "red", port=18021, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    assert _run_rollout(base, env, "red", str(rel1), "--skip-health").returncode == 0
    assert _run_rollout(base, env, "red", str(rel2)).returncode == 0
    before = len(_rollout_calls(_log_lines(systemctl_log)))

    result = _run_rollout(base, env, "red", "--rollback", extra_env={"CURL_MODE": "fail"})

    assert result.returncode == 1
    assert "health" in result.stderr.lower()
    assert (base / "red").readlink() == rel2.resolve()
    assert (base / ".red.previous").readlink() == rel1.resolve()
    assert len(_rollout_calls(_log_lines(systemctl_log))) - before == 3


@pytest.mark.parametrize(
    "args",
    [
        ("green", "RELEASE_DIR"),
        ("blue",),
        ("red", "--rollback", "EXTRA"),
        ("blue", "RELEASE_DIR", "--unknown"),
    ],
)
def test_rollout_rejects_invalid_usage_without_side_effects(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    _write_instance_env(base, "red", port=18021, marker=marker)
    release = _make_release(tmp_path, "rel-1")
    resolved = tuple(str(release) if arg == "RELEASE_DIR" else arg for arg in args)

    result = _run_rollout(base, env, *resolved)

    assert result.returncode == 2
    assert result.stderr.strip()
    assert not (base / "blue").exists()
    assert not (base / "red").exists()
    assert _log_lines(systemctl_log) == []
    assert _log_lines(curl_log) == []


def test_rollout_requires_release_directory_containing_app(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    _write_instance_env(base, "blue", port=18020, marker=marker)
    rel1 = _make_release(tmp_path, "rel-existing")
    (base / "blue").symlink_to(rel1.resolve())

    missing = tmp_path / "releases" / "does-not-exist"
    no_app = tmp_path / "releases" / "no-app"
    no_app.mkdir(parents=True)
    (no_app / "README.txt").write_text("not an app release\n", encoding="utf-8")

    for candidate in (missing, no_app):
        result = _run_rollout(base, env, "blue", str(candidate))
        assert result.returncode != 0
        assert result.stderr.strip()
        assert (base / "blue").readlink() == rel1.resolve()
    assert _log_lines(systemctl_log) == []
    assert _log_lines(curl_log) == []


def test_rollout_invalid_port_does_not_switch_symlink(tmp_path: Path) -> None:
    marker = tmp_path / "must-not-exist"
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    env_file = _write_instance_env(base, "blue", port=18020, marker=marker)
    env_file.write_text(
        env_file.read_text(encoding="utf-8").replace(
            "POTAETO_MCP_PORT=18020", "POTAETO_MCP_PORT=not-a-port"
        ),
        encoding="utf-8",
    )
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    (base / "blue").symlink_to(rel1.resolve())

    result = _run_rollout(base, env, "blue", str(rel2))

    assert result.returncode != 0
    assert (base / "blue").readlink() == rel1.resolve()
    assert _log_lines(systemctl_log) == []
    assert _log_lines(curl_log) == []


def test_readme_contains_operator_runbook_sections() -> None:
    readme = _read(README_PATH)
    for expected in (
        "127.0.0.1:8020",
        "127.0.0.1:8021",
        "blue",
        "red",
        "loopback",
        "~/potaeto-mcp",
        "~/potaeto/data",
        "releases/<sha>",
        "potaeto-mcp@blue",
        "potaeto-mcp@red",
        "POTAETO_MCP_ALLOWED_ORIGINS",
        "POTAETO_MCP_TOKEN",
        "openssl rand -hex 32",
        "rollout.sh",
        "--rollback",
        "--skip-health",
        "restrict,command=",
        "/home/operator/potaeto-mcp/bin/run-stdio.sh",
        "authorized_keys",
        "id_ed25519_potaeto_mcp",
        "IdentitiesOnly=yes",
        "BatchMode=yes",
        "agent-host",
        "mcp",
        "servers",
        "potaeto",
        "tools.potaeto",
        "healthz",
        "401",
        "403",
        "Origin",
        "ss ",
        "600",
        "read-only",
        "Caddy",
        "Tunnel",
    ):
        assert expected in readme, f"README missing: {expected}"
    _assert_pii_safe(readme)


def test_all_deploy_artifacts_are_pii_safe() -> None:
    for path in (UNIT_PATH, STDIO_PATH, ROLLOUT_PATH, README_PATH):
        _assert_pii_safe(_read(path))


def test_rollout_rejects_role_mismatch_shared_port_and_permissions(tmp_path: Path) -> None:
    base, env, systemctl_log, curl_log = _make_rollout_env(tmp_path)
    marker = tmp_path / "must-not-exist"
    _write_instance_env(base, "blue", port=18020, marker=marker)
    _write_instance_env(base, "red", port=18020, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    (base / "red").symlink_to(rel1.resolve())

    shared = _run_rollout(base, env, "red", str(rel2))
    assert shared.returncode != 0
    assert "share" in shared.stderr.lower()
    assert (base / "red").readlink() == rel1.resolve()
    assert _log_lines(systemctl_log) == []

    _write_instance_env(base, "red", port=18021, marker=marker)
    env_path = base / "instances" / "red.env"
    env_path.write_text(
        env_path.read_text().replace("POTAETO_MCP_ROLE=red", "POTAETO_MCP_ROLE=blue")
    )
    mismatch = _run_rollout(base, env, "red", str(rel2))
    assert mismatch.returncode != 0
    assert "role" in mismatch.stderr.lower()
    assert (base / "red").readlink() == rel1.resolve()

    _write_instance_env(base, "red", port=18021, marker=marker)
    env_path.chmod(0o644)
    perms = _run_rollout(base, env, "red", str(rel2))
    assert perms.returncode != 0
    assert "600" in perms.stderr
    assert (base / "red").readlink() == rel1.resolve()


def test_rollout_rejects_wrong_role_health_and_holds_lock(tmp_path: Path) -> None:
    import fcntl

    base, env, systemctl_log, _ = _make_rollout_env(tmp_path)
    marker = tmp_path / "must-not-exist"
    _write_instance_env(base, "red", port=18021, marker=marker)
    rel1 = _make_release(tmp_path, "rel-1")
    rel2 = _make_release(tmp_path, "rel-2")
    (base / "red").symlink_to(rel1.resolve())

    wrong_role = _run_rollout(
        base, env, "red", str(rel2), extra_env={"CURL_ROLE": "blue"}
    )
    assert wrong_role.returncode == 1
    assert "health" in wrong_role.stderr.lower()
    assert (base / "red").readlink() == rel1.resolve()

    lock_path = base / ".red.lock"
    with open(lock_path, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = _run_rollout(base, env, "red", str(rel2))
    assert locked.returncode != 0
    assert "progress" in locked.stderr.lower()
    assert (base / "red").readlink() == rel1.resolve()
