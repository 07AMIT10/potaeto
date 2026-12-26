"""Tests for repository tooling: module catalog CLI, boundary checker, PII scan.

These guard the automation that keeps the modular monorepo honest, using both
the real repository and synthetic trees so enforcement rules are proven to
catch violations (not just pass on the happy path).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _load_script(name: str) -> ModuleType:
    module_name = f"_repo_tool_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(
        module_name, SCRIPTS_DIR / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_repo_catalog_and_boundaries_commands_pass():
    import subprocess

    catalog = subprocess.run(
        [sys.executable, "scripts/modules.py", "check"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert catalog.returncode == 0, catalog.stdout + catalog.stderr
    boundaries = subprocess.run(
        [sys.executable, "scripts/check_boundaries.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert boundaries.returncode == 0, boundaries.stdout + boundaries.stderr


def test_route_discovery_maps_next_pages_and_ignores_groups(tmp_path, monkeypatch):
    cli = _load_script("modules")
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    _write(tmp_path / "src/app/page.tsx")
    _write(tmp_path / "src/app/(app)/chat/page.tsx")
    _write(tmp_path / "src/app/journal/record/page.tsx")
    assert cli._route_paths() == {"/", "/chat", "/journal/record"}


def test_load_manifests_tolerates_malformed_order(tmp_path, monkeypatch, capsys):
    cli = _load_script("modules")
    monkeypatch.setattr(cli, "MODULES_DIR", tmp_path / "modules")
    _write(
        tmp_path / "modules/alpha/module.toml",
        'schema = 1\nid = "alpha"\ntitle = "Alpha"\nstatus = "stable"\norder = "soon"\n',
    )
    loaded = cli.load_manifests()
    assert [m.id for m in loaded] == ["alpha"]
    cli.cmd_list(None)
    assert "alpha" in capsys.readouterr().out


def test_path_overlap_detection_and_errors(tmp_path, monkeypatch):
    cli = _load_script("modules")
    assert cli._path_patterns_overlap("src/modules/a", "src/modules/a/x.ts")
    assert cli._path_patterns_overlap("src/modules/*", "src/modules/a")
    assert not cli._path_patterns_overlap("src/modules/a", "src/modules/ab")
    manifests = [
        cli.Manifest(
            path=tmp_path / "a/module.toml",
            data={"id": "a", "paths": {"frontend": ["src/modules/shared"]}},
            id="a",
        ),
        cli.Manifest(
            path=tmp_path / "b/module.toml",
            data={"id": "b", "paths": {"frontend": ["src/modules/shared/x"]}},
            id="b",
        ),
    ]
    errors: list[str] = []
    cli._validate_owned_path_overlaps(manifests, errors)
    assert errors and "owned path overlap" in errors[0]


def test_pii_scanner_narrow_directives_and_new_categories():
    pii = _load_script("check_pii")

    # Build trigger strings at runtime so this test file itself stays clean
    # under the scanner it exercises.
    email = "owner@" + "notexample.org"
    email_with_allow = pii.scan_line(
        f"{email}  # pii-scan: allow-private-ip",
        file_allows_private_ip=False,
        denylist=[],
    )
    assert "email" in email_with_allow
    assert "private-ip" not in email_with_allow

    allowed_ip = pii.scan_line(
        "http://192.168.1.5/x  # pii-scan: allow-private-ip",
        file_allows_private_ip=False,
        denylist=[],
    )
    assert "private-ip" not in allowed_ip

    mac = ":".join(["aa", "bb", "cc", "dd", "ee", "ff"])
    assert "mac-address" in pii.scan_line(
        f"mac {mac}", file_allows_private_ip=False, denylist=[]
    )
    assert "home-path" in pii.scan_line(
        "/Us" + "ers/alice/project", file_allows_private_ip=False, denylist=[]
    )
    assert not pii.scan_line(
        "/Users/operator/project", file_allows_private_ip=False, denylist=[]
    )
    assert "denylist" in pii.scan_line(
        "a Secret-" + "Name value",
        file_allows_private_ip=False,
        denylist=["secret-name"],
    )


def _backend_repo(tmp_path: Path, cb, monkeypatch):
    app_dir = tmp_path / "apps/orchestrator/app"
    monkeypatch.setattr(cb, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cb, "APP_DIR", app_dir)
    _write(app_dir / "modules/alpha/__init__.py", '__all__ = ["Alpha"]\n')
    _write(app_dir / "modules/alpha/module.py", "Alpha = 1\n")
    _write(app_dir / "modules/beta/__init__.py", '__all__ = ["Public"]\n')
    _write(app_dir / "modules/beta/module.py", "Public = 1\n")
    _write(app_dir / "modules/beta/internal.py", "Secret = 1\n")
    return app_dir


def test_boundary_checker_backend_catches_relative_and_package_bypasses(
    tmp_path, monkeypatch
):
    cb = _load_script("check_boundaries")
    app_dir = _backend_repo(tmp_path, cb, monkeypatch)
    arch = {"backend": {"composition": []}}
    no_deps = {
        "alpha": cb.Manifest("alpha", {"id": "alpha", "depends_on": [], "paths": {}}),
        "beta": cb.Manifest("beta", {"id": "beta", "depends_on": [], "paths": {}}),
    }

    _write(app_dir / "modules/alpha/repo.py", "from ..beta import Public\n")
    errors = cb.check_backend(no_deps, arch)
    assert any("undeclared dependency 'beta'" in error for error in errors), errors

    with_deps = {
        **no_deps,
        "alpha": cb.Manifest(
            "alpha", {"id": "alpha", "depends_on": ["beta"], "paths": {}}
        ),
    }
    assert cb.check_backend(with_deps, arch) == []

    _write(
        app_dir / "modules/alpha/repo.py",
        "from app.modules.beta.internal import Secret\n",
    )
    errors = cb.check_backend(with_deps, arch)
    assert any("deep-imports" in error for error in errors), errors

    _write(app_dir / "modules/alpha/repo.py", "from app import main\n")
    errors = cb.check_backend(no_deps, arch)
    assert any("from app import" in error for error in errors), errors

    _write(
        app_dir / "modules/alpha/repo.py",
        'from importlib import import_module\nimport_module("app.modules.beta")\n',
    )
    errors = cb.check_backend(no_deps, arch)
    assert any("dynamic import" in error for error in errors), errors


def test_boundary_checker_frontend_enforces_layers(tmp_path, monkeypatch):
    cb = _load_script("check_boundaries")
    monkeypatch.setattr(cb, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cb, "SRC_DIR", tmp_path / "src")
    _write(tmp_path / "src/lib/core/client.ts", "export const x = 1;\n")
    _write(tmp_path / "src/modules/beta/index.ts", "export const y = 1;\n")
    _write(tmp_path / "src/modules/beta/y.ts", "export const y = 1;\n")
    _write(tmp_path / "src/modules/alpha/index.ts", "export const a = 1;\n")
    _write(tmp_path / "src/components/chat/ChatBase.tsx", "export const c = 1;\n")
    manifests = {
        "alpha": cb.Manifest(
            "alpha",
            {
                "id": "alpha",
                "frontend_depends_on": [],
                "paths": {
                    "frontend": ["src/modules/alpha"],
                    "frontend_public": ["src/modules/alpha/index.ts"],
                },
            },
        ),
        "beta": cb.Manifest(
            "beta",
            {
                "id": "beta",
                "frontend_depends_on": [],
                "paths": {
                    "frontend": ["src/modules/beta"],
                    "frontend_public": ["src/modules/beta/index.ts"],
                },
            },
        ),
    }
    arch = {"frontend": {"platform": ["src/lib/core/**"]}}

    _write(
        tmp_path / "src/lib/core/bad.ts",
        "import { y } from '@/modules/beta';\n",
    )
    errors = cb.check_frontend(manifests, arch)
    assert any("platform imports module" in error for error in errors), errors

    _write(tmp_path / "src/lib/core/bad.ts", "export const ok = 1;\n")
    _write(
        tmp_path / "src/modules/alpha/x.ts",
        "import { y } from '@/modules/beta';\n",
    )
    errors = cb.check_frontend(manifests, arch)
    assert any("undeclared frontend dependency 'beta'" in error for error in errors), errors

    declared = {
        **manifests,
        "alpha": cb.Manifest(
            "alpha",
            {
                "id": "alpha",
                "frontend_depends_on": ["beta"],
                "paths": {
                    "frontend": ["src/modules/alpha"],
                    "frontend_public": ["src/modules/alpha/index.ts"],
                },
            },
        ),
    }
    assert cb.check_frontend(declared, arch) == []

    _write(
        tmp_path / "src/modules/alpha/x.ts",
        "import { y } from '@/modules/beta/y';\n",
    )
    errors = cb.check_frontend(declared, arch)
    assert any("frontend_public entry" in error for error in errors), errors

    _write(
        tmp_path / "src/modules/alpha/x.ts",
        "import { c } from '@/components/chat/ChatBase';\n",
    )
    errors = cb.check_frontend(declared, arch)
    assert any("imports shell" in error for error in errors), errors

    # Normalized @/ traversal must not disguise a cross-module deep import.
    _write(
        tmp_path / "src/modules/alpha/x.ts",
        "import { y } from '@/modules/alpha/../beta/y';\n",
    )
    errors = cb.check_frontend(declared, arch)
    assert any(
        "frontend_public entry" in error and "alpha/../beta/y" in error
        for error in errors
    ), errors

    _write(
        tmp_path / "src/modules/alpha/x.ts",
        "import { z } from '@/../../outside';\n",
    )
    errors = cb.check_frontend(declared, arch)
    assert any("escapes src" in error for error in errors), errors


def test_architecture_config_validation_catches_typos_and_overlap(
    tmp_path, monkeypatch
):
    cb = _load_script("check_boundaries")
    monkeypatch.setattr(cb, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cb, "SRC_DIR", tmp_path / "src")
    _write(tmp_path / "src/lib/core/client.ts", "export const x = 1;\n")
    manifests = {
        "alpha": cb.Manifest(
            "alpha",
            {"id": "alpha", "paths": {"frontend": ["src/lib/core/overlap"]}},
        )
    }
    arch = {
        "schema": 1,
        "backend": {"composition": []},
        "frontend": {"platform": ["src/lib/core/**", "src/typo/**"]},
    }
    errors = cb._validate_architecture(manifests, arch)
    assert any("matches no files" in error and "src/typo" in error for error in errors)
    assert any("overlaps platform" in error for error in errors)
