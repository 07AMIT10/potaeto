#!/usr/bin/env python3
"""Potaeto module catalog CLI.

Every feature module lives in ``modules/<id>/module.toml`` with its docs
(``README.md``, ``DESIGN.md``, ``PATTERNS.md``, ``AGENTS.md``). This script is
the single entry point for working with that catalog:

    python3 scripts/modules.py list
    python3 scripts/modules.py graph
    python3 scripts/modules.py validate
    python3 scripts/modules.py generate
    python3 scripts/modules.py generate --check
    python3 scripts/modules.py test <id> [--backend] [--frontend]

No third-party Python packages are required (stdlib only, Python 3.11+).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULES_DIR = REPO_ROOT / "modules"
CATALOG_TS = REPO_ROOT / "src" / "lib" / "modules" / "catalog.generated.ts"
OVERLAYS_TSX = (
    REPO_ROOT / "src" / "components" / "modules" / "ModuleOverlays.generated.tsx"
)
MODULES_DOC = REPO_ROOT / "docs" / "MODULES.md"

REQUIRED_DOCS = ("README.md", "DESIGN.md", "PATTERNS.md", "AGENTS.md")
VALID_STATUSES = ("stable", "beta", "experimental")


@dataclass
class Manifest:
    path: Path
    data: dict[str, Any]
    id: str
    errors: list[str] = field(default_factory=list)

    @property
    def ui(self) -> dict[str, Any] | None:
        ui = self.data.get("ui")
        return ui if isinstance(ui, dict) else None

    @property
    def paths(self) -> dict[str, list[str]]:
        raw = self.data.get("paths", {})
        return {
            key: list(value) if isinstance(value, list) else []
            for key, value in raw.items()
        }

    @property
    def depends_on(self) -> list[str]:
        return list(self.data.get("depends_on", []))

    @property
    def frontend_depends_on(self) -> list[str]:
        return list(self.data.get("frontend_depends_on", []))


def load_manifests() -> list[Manifest]:
    manifests: list[Manifest] = []
    if not MODULES_DIR.is_dir():
        return manifests
    for toml_path in sorted(MODULES_DIR.glob("*/module.toml")):
        with toml_path.open("rb") as handle:
            data = tomllib.load(handle)
        module_id = data.get("id") or toml_path.parent.name
        manifests.append(
            Manifest(path=toml_path, data=data, id=str(module_id), errors=[])
        )
    def sort_key(m: Manifest) -> tuple[int, str]:
        order = m.data.get("order", 100)
        return (order if isinstance(order, int) and not isinstance(order, bool) else 100, m.id)

    manifests.sort(key=sort_key)
    return manifests


def _expand(pattern: str) -> list[Path]:
    pattern = pattern.strip()
    if not pattern:
        return []
    if any(ch in pattern for ch in "*?["):
        return sorted(REPO_ROOT.glob(pattern))
    path = REPO_ROOT / pattern
    return [path] if path.exists() else []


def _descriptor_facts(module_id: str) -> dict[str, Any] | None:
    descriptor = (
        REPO_ROOT
        / "apps"
        / "orchestrator"
        / "app"
        / "modules"
        / module_id
        / "module.py"
    )
    if not descriptor.is_file():
        return None
    tree = ast.parse(descriptor.read_text(encoding="utf-8"))
    call = None
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "MODULE"
                for target in node.targets
            )
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "PotaetoModule"
        ):
            call = node.value
            break
    if call is None:
        return None
    facts: dict[str, Any] = {}
    for kw in call.keywords:
        if kw.arg in {"id", "title", "order", "depends_on", "summary"}:
            try:
                facts[kw.arg] = ast.literal_eval(kw.value)
            except (ValueError, SyntaxError, TypeError):
                facts[kw.arg] = None
    return facts


def _check_cycles(graph: dict[str, list[str]], label: str, errors: list[str]) -> None:
    state: dict[str, int] = {}

    def visit(node: str, trail: list[str]) -> None:
        if state.get(node) == 1:
            cycle = " -> ".join(trail + [node])
            errors.append(f"{label} dependency cycle: {cycle}")
            return
        if state.get(node) == 2:
            return
        state[node] = 1
        for dep in graph.get(node, []):
            visit(dep, trail + [node])
        state[node] = 2

    for node in graph:
        visit(node, [])


def _route_paths() -> set[str]:
    """Route URLs served by Next.js page files under src/app."""
    routes: set[str] = set()
    app_dir = REPO_ROOT / "src" / "app"
    if not app_dir.is_dir():
        return routes
    for page in app_dir.rglob("page.tsx"):
        parts = [
            part
            for part in page.parent.relative_to(app_dir).parts
            if not (part.startswith("(") and part.endswith(")"))
        ]
        routes.add("/" + "/".join(parts))
    return routes


def _path_patterns_overlap(a: str, b: str) -> bool:
    """Best-effort static overlap check for owned path globs."""
    def base(pattern: str) -> str:
        return pattern.rstrip("/").split("*", 1)[0].rstrip("/")

    abase, bbase = base(a), base(b)
    if not abase or not bbase:
        return True
    return abase == bbase or abase.startswith(bbase + "/") or bbase.startswith(abase + "/")


def _validate_owned_path_overlaps(
    manifests: list[Manifest], errors: list[str]
) -> None:
    claims: list[tuple[str, str, str]] = []
    for manifest in manifests:
        for key in ("backend", "frontend", "frontend_public", "native", "deploy"):
            for pattern in manifest.paths.get(key, []):
                claims.append((manifest.id, key, pattern))
    for i, (mid_a, key_a, pat_a) in enumerate(claims):
        for mid_b, key_b, pat_b in claims[i + 1 :]:
            if mid_a == mid_b:
                continue
            if _path_patterns_overlap(pat_a, pat_b):
                errors.append(
                    f"owned path overlap: modules/{mid_a} paths.{key_a} {pat_a!r} "
                    f"vs modules/{mid_b} paths.{key_b} {pat_b!r}"
                )


def validate_manifests(manifests: list[Manifest]) -> list[str]:
    errors: list[str] = []
    ids = {m.id for m in manifests}
    if len(ids) != len(manifests):
        errors.append("duplicate module id in modules/*/module.toml")
    backend_graph: dict[str, list[str]] = {}
    frontend_graph: dict[str, list[str]] = {}
    routes = _route_paths()
    overlay_keys: dict[str, str] = {}
    overlay_exports: dict[str, str] = {}
    _validate_owned_path_overlaps(manifests, errors)

    for manifest in manifests:
        data = manifest.data
        mid = manifest.id

        def err(message: str, mid: str = mid) -> None:
            errors.append(f"modules/{mid}: {message}")

        if data.get("schema") != 1:
            err("schema must be 1")
        if data.get("id") != manifest.path.parent.name:
            err(f"id {data.get('id')!r} must match folder name")
        if not str(data.get("title", "")).strip():
            err("title is required")
        if not str(data.get("summary", "")).strip():
            err("summary is required")
        status = data.get("status")
        if status not in VALID_STATUSES:
            err(f"status must be one of {VALID_STATUSES}")
        if not isinstance(data.get("order"), int) or isinstance(data.get("order"), bool):
            err("order must be an integer")

        depends = manifest.depends_on
        frontend_depends = manifest.frontend_depends_on
        backend_graph[mid] = depends
        frontend_graph[mid] = frontend_depends
        for dep in depends:
            if dep not in ids:
                err(f"depends_on unknown module {dep!r}")
            if dep == mid:
                err("depends_on itself")
        for dep in frontend_depends:
            if dep not in ids:
                err(f"frontend_depends_on unknown module {dep!r}")
            if dep == mid:
                err("frontend_depends_on itself")

        # Descriptor parity: the runtime Python descriptor is the source of
        # truth for backend wiring; the manifest must not drift from it.
        facts = _descriptor_facts(mid)
        if facts is None:
            err("missing apps/orchestrator/app/modules/<id>/module.py descriptor")
        else:
            if facts.get("id") != mid:
                err(f"descriptor id {facts.get('id')!r} != {mid!r}")
            if facts.get("order") != data.get("order"):
                err(
                    f"descriptor order {facts.get('order')!r} != manifest order "
                    f"{data.get('order')!r}"
                )
            if facts.get("title") != data.get("title"):
                err(
                    f"descriptor title {facts.get('title')!r} != manifest title "
                    f"{data.get('title')!r}"
                )
            if facts.get("summary") != data.get("summary"):
                err("descriptor summary != manifest summary")
            if tuple(facts.get("depends_on") or ()) != tuple(depends):
                err(
                    "descriptor depends_on "
                    f"{tuple(facts.get('depends_on') or ())!r} != manifest "
                    f"{tuple(depends)!r}"
                )
        init_file = (
            REPO_ROOT
            / "apps"
            / "orchestrator"
            / "app"
            / "modules"
            / mid
            / "__init__.py"
        )
        if not init_file.is_file():
            err("missing module __init__.py (public API)")

        paths = manifest.paths
        if not paths.get("backend"):
            err("paths.backend is required")
        for field_name in (
            "backend",
            "frontend",
            "frontend_public",
            "native",
            "deploy",
        ):
            for pattern in paths.get(field_name, []):
                if not _expand(pattern):
                    err(f"paths.{field_name} pattern matches nothing: {pattern}")
        if not paths.get("backend_tests"):
            err("paths.backend_tests is required")
        for pattern in paths.get("backend_tests", []):
            matches = _expand(pattern)
            if not matches:
                err(f"paths.backend_tests pattern matches nothing: {pattern}")
            for match in matches:
                if match.suffix != ".py" or not match.name.startswith("test_"):
                    err(
                        f"paths.backend_tests must match test_*.py files: {pattern} "
                        f"(matched {match.relative_to(REPO_ROOT).as_posix()})"
                    )
                try:
                    match.resolve().relative_to(
                        (REPO_ROOT / "apps" / "orchestrator").resolve()
                    )
                except ValueError:
                    err(
                        f"paths.backend_tests must live under apps/orchestrator: {pattern}"
                    )
        docs = paths.get("docs", [])
        if f"modules/{mid}" not in docs:
            err(f"paths.docs must include modules/{mid}")

        docs_dir = REPO_ROOT / "modules" / mid
        for name in REQUIRED_DOCS:
            doc_path = docs_dir / name
            if not doc_path.is_file():
                err(f"missing docs file modules/{mid}/{name}")
            elif "Documentation pass pending" in doc_path.read_text(encoding="utf-8"):
                err(f"modules/{mid}/{name} still contains the placeholder text")

        # Migrations are optional, but names must be well-formed and unique.
        migrations_dir = (
            REPO_ROOT
            / "apps"
            / "orchestrator"
            / "app"
            / "modules"
            / mid
            / "migrations"
        )
        if migrations_dir.is_dir():
            seen_versions: set[int] = set()
            for sql in sorted(migrations_dir.glob("*.sql")):
                stem = sql.name.split("_", 1)[0]
                if len(stem) != 4 or not stem.isdigit():
                    err(f"migration {sql.name} must start with 4 digits and _")
                    continue
                version = int(stem)
                if version in seen_versions:
                    err(f"duplicate migration version {version}")
                seen_versions.add(version)

        ui = manifest.ui
        if ui is not None:
            if not str(ui.get("icon", "")).strip():
                err("[ui].icon is required when [ui] is present")
            href = str(ui.get("href", ""))
            if not href.startswith("/"):
                err("[ui].href must start with '/'")
            elif href not in routes:
                err(f"[ui].href has no matching src/app page route: {href}")
            for flag in ("home_tile", "home_nav"):
                if flag in ui and not isinstance(ui[flag], bool):
                    err(f"[ui].{flag} must be a boolean")
            for order_key in ("tile_order", "nav_order"):
                if order_key in ui and (
                    not isinstance(ui[order_key], int)
                    or isinstance(ui[order_key], bool)
                ):
                    err(f"[ui].{order_key} must be an integer")
            for label_key in ("nav_label", "tile_label"):
                if label_key in ui and not isinstance(ui[label_key], str):
                    err(f"[ui].{label_key} must be a string")
            overlays = ui.get("overlays", [])
            if not isinstance(overlays, list):
                err("[ui].overlays must be an array")
                overlays = []
            for overlay in overlays:
                if not isinstance(overlay, dict):
                    err("ui.overlays entries must be tables")
                    continue
                export = overlay.get("export")
                source = overlay.get("from")
                key = overlay.get("key")
                if not (export and source and key):
                    err("ui.overlays entries need export, from, and key")
                    continue
                if key in overlay_keys:
                    err(
                        f"duplicate overlay key {key!r} (also {overlay_keys[key]})"
                    )
                overlay_keys[str(key)] = mid
                if export in overlay_exports:
                    err(
                        f"duplicate overlay export {export!r} "
                        f"(also {overlay_exports[export]})"
                    )
                overlay_exports[str(export)] = mid
                if not str(source).startswith("@/"):
                    err(f"overlay from must be an @/ alias: {source}")
                    continue
                target = REPO_ROOT / "src" / str(source)[2:]
                candidate = target.with_suffix(".tsx")
                candidate_ts = target.with_suffix(".ts")
                file_path = candidate if candidate.exists() else candidate_ts
                if not file_path.is_file():
                    err(f"overlay component not found: {source}")
                elif not re.search(
                    rf"export\s+(?:default\s+)?(?:async\s+)?"
                    rf"(?:function|const|let|class)\s+{re.escape(str(export))}\b",
                    file_path.read_text(encoding="utf-8"),
                ):
                    err(f"overlay source does not export {export}: {source}")

        if any(value.startswith("..") for value in paths.get("frontend", [])):
            err("paths.frontend must stay inside the repository")

    _check_cycles(backend_graph, "backend", errors)
    _check_cycles(frontend_graph, "frontend", errors)
    return errors


def _ui_modules(manifests: list[Manifest]) -> list[Manifest]:
    return [m for m in manifests if m.ui is not None]


def _status(manifest: Manifest) -> str:
    return str(manifest.data.get("status", "stable"))


def render_catalog(manifests: list[Manifest]) -> str:
    entries = []
    for manifest in _ui_modules(manifests):
        ui = manifest.ui or {}
        entries.append(
            {
                "id": manifest.id,
                "title": str(manifest.data.get("title", manifest.id)),
                "summary": str(manifest.data.get("summary", "")),
                "icon": str(ui.get("icon", "")),
                "href": str(ui.get("href", "")),
                "status": _status(manifest),
                "homeTile": bool(ui.get("home_tile", False)),
                "tileOrder": int(ui.get("tile_order", 100)),
                "homeNav": bool(ui.get("home_nav", False)),
                "navOrder": int(ui.get("nav_order", 100)),
                "navLabel": str(ui.get("nav_label", "")),
                "tileLabel": str(ui.get("tile_label", "")),
            }
        )
    entries.sort(key=lambda e: (int(e["tileOrder"]), e["id"]))
    lines = [
        "// AUTO-GENERATED by `python3 scripts/modules.py generate`; do not edit by hand.",
        "// Source of truth: modules/<id>/module.toml ([ui] tables).",
        "",
        "export type ModuleStatus = 'stable' | 'beta' | 'experimental';",
        "",
        "export interface FrontendModuleEntry {",
        "  id: string;",
        "  title: string;",
        "  summary: string;",
        "  icon: string;",
        "  href: string;",
        "  status: ModuleStatus;",
        "  homeTile: boolean;",
        "  tileOrder: number;",
        "  homeNav: boolean;",
        "  navOrder: number;",
        "  navLabel: string;",
        "  tileLabel: string;",
        "}",
        "",
        "export const FRONTEND_MODULES: readonly FrontendModuleEntry[] = [",
    ]
    for entry in entries:
        lines.append("  {")
        for key in (
            "id",
            "title",
            "summary",
            "icon",
            "href",
            "status",
            "homeTile",
            "tileOrder",
            "homeNav",
            "navOrder",
            "navLabel",
            "tileLabel",
        ):
            value = json.dumps(entry[key])
            lines.append(f"    {key}: {value},")
        lines.append("  },")
    lines.append("];")
    lines.append("")
    return "\n".join(lines)


def render_overlays(manifests: list[Manifest]) -> str:
    overlays: list[tuple[str, str, str]] = []
    for manifest in manifests:
        ui = manifest.ui or {}
        for overlay in ui.get("overlays", []):
            overlays.append(
                (
                    str(overlay["export"]),
                    str(overlay["from"]),
                    str(overlay.get("key", overlay["export"])),
                )
            )
    lines = [
        "'use client';",
        "",
        "// AUTO-GENERATED by `python3 scripts/modules.py generate`; do not edit by hand.",
        "// Source of truth: modules/<id>/module.toml ([ui].overlays).",
    ]
    if not overlays:
        lines += ["", "export function ModuleOverlays() {", "  return null;", "}"]
    else:
        lines.append("")
        for export, source, _key in overlays:
            lines.append(f"import {{ {export} }} from '{source}';")
        lines += ["", "export function ModuleOverlays() {", "  return (", "    <>"]
        for export, _source, key in overlays:
            lines.append(f"      <{export} key={json.dumps(key)} />")
        lines += ["    </>", "  );", "}"]
    lines.append("")
    return "\n".join(lines)


def render_modules_doc(manifests: list[Manifest]) -> str:
    lines = [
        "<!-- AUTO-GENERATED by `python3 scripts/modules.py generate`; do not edit by hand. -->",
        "",
        "# Module Catalog",
        "",
        "Feature modules are independent vertical slices. Each module owns its manifest",
        "and docs under `modules/<id>/`, its backend slice under",
        "`apps/orchestrator/app/modules/<id>/`, and optionally a frontend slice under",
        "`src/modules/<id>/` plus native/deploy artifacts. See",
        "[ARCHITECTURE.md](ARCHITECTURE.md) for the contract and",
        "[MODULE_GUIDE.md](MODULE_GUIDE.md) for how to add a module.",
        "",
        "| Module | Status | Surfaces | Depends on (backend / frontend) | Docs | Test |",
        "|---|---|---|---|---|---|",
    ]
    for manifest in manifests:
        paths = manifest.paths
        surfaces = []
        if paths.get("backend"):
            surfaces.append("backend")
        if paths.get("frontend"):
            surfaces.append("frontend")
        if paths.get("native"):
            surfaces.append("native")
        if paths.get("deploy"):
            surfaces.append("deploy")
        backend_deps = ", ".join(manifest.depends_on) or "—"
        frontend_deps = ", ".join(manifest.frontend_depends_on) or "—"
        title = str(manifest.data.get("title", manifest.id))
        lines.append(
            f"| [`{manifest.id}`](../modules/{manifest.id}/README.md) — {title} "
            f"| {_status(manifest)} "
            f"| {', '.join(surfaces) or '—'} "
            f"| {backend_deps} / {frontend_deps} "
            f"| [README](../modules/{manifest.id}/README.md) · "
            f"[DESIGN](../modules/{manifest.id}/DESIGN.md) · "
            f"[PATTERNS](../modules/{manifest.id}/PATTERNS.md) · "
            f"[AGENTS](../modules/{manifest.id}/AGENTS.md) "
            f"| `python3 scripts/modules.py test {manifest.id}` |"
        )
    lines += [
        "",
        "## Dependency Graph",
        "",
        "Arrows point from a module to the modules it depends on. Backend edges are",
        "enforced by `scripts/check_boundaries.py`; frontend edges are declared via",
        "`frontend_depends_on` and also enforced.",
        "",
        "```mermaid",
        "graph LR",
    ]
    for manifest in manifests:
        for dep in manifest.depends_on:
            lines.append(f"  {manifest.id} --> {dep}")
        for dep in manifest.frontend_depends_on:
            lines.append(f"  {manifest.id} -.->|ui| {dep}")
    lines += [
        "```",
        "",
        "## Kernel and Composition Roots",
        "",
        "- Backend kernel lives in `apps/orchestrator/app/` outside `modules/`:",
        "  agent runtime, providers, scheduler, tools registry, auth, sync, DB kernel.",
        "- Backend composition roots: `apps/orchestrator/app/{main,cli,module_system}.py`",
        "  (discover modules; never name one directly).",
        "- Frontend shell: any `src/**` file not claimed by a module manifest and not",
        "  listed as platform in `architecture.toml` (Next routes not owned by a",
        "  module, chat/tasks workspace UI, shared root components). Shell may",
        "  compose platform and modules.",
        "- Frontend platform: the patterns listed under `[frontend].platform` in",
        "  `architecture.toml` (core, auth, storage, native bridge, providers, sync,",
        "  generated module catalog, and other shared libraries). Platform imports",
        "  platform only; modules import platform and their declared dependencies",
        "  through `frontend_public` entries.",
        "",
    ]
    return "\n".join(lines)


def _check_or_write(path: Path, content: str, *, check: bool) -> bool:
    current = path.read_text(encoding="utf-8") if path.exists() else None
    if check:
        if current != content:
            print(f"drift: {path.relative_to(REPO_ROOT)} is out of date")
            return False
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    print(f"wrote {path.relative_to(REPO_ROOT)}")
    return True


def cmd_validate(args: argparse.Namespace) -> int:
    del args
    manifests = load_manifests()
    errors = validate_manifests(manifests)
    if errors:
        print(f"module catalog: {len(errors)} error(s)")
        for error in errors:
            print(f"  - {error}")
        return 1
    print(f"module catalog: OK ({len(manifests)} modules)")
    return 0


def cmd_generate(args: argparse.Namespace) -> int:
    manifests = load_manifests()
    errors = validate_manifests(manifests)
    if errors:
        print(f"module catalog: {len(errors)} error(s)")
        for error in errors:
            print(f"  - {error}")
        return 1
    ok = True
    ok &= _check_or_write(CATALOG_TS, render_catalog(manifests), check=args.check)
    ok &= _check_or_write(OVERLAYS_TSX, render_overlays(manifests), check=args.check)
    ok &= _check_or_write(MODULES_DOC, render_modules_doc(manifests), check=args.check)
    if args.check and not ok:
        print("run `python3 scripts/modules.py generate` to refresh generated files")
    return 0 if ok else 1


def cmd_check(args: argparse.Namespace) -> int:
    rc = cmd_validate(args)
    if rc:
        return rc
    return cmd_generate(argparse.Namespace(check=True))


def cmd_list(args: argparse.Namespace) -> int:
    del args
    for manifest in load_manifests():
        deps = ", ".join(manifest.depends_on) or "-"
        order = manifest.data.get("order", 100)
        order_text = f"{order:3d}" if isinstance(order, int) else str(order)
        print(
            f"{manifest.id:12s} {_status(manifest):12s} "
            f"order={order_text} deps={deps}"
        )
    return 0


def cmd_graph(args: argparse.Namespace) -> int:
    del args
    manifests = load_manifests()
    for manifest in manifests:
        edges = [f"backend->{dep}" for dep in manifest.depends_on]
        edges += [f"frontend->{dep}" for dep in manifest.frontend_depends_on]
        print(f"{manifest.id}: " + (", ".join(edges) if edges else "(no deps)"))
    return 0


def _expand_test_paths(patterns: list[str]) -> list[Path]:
    seen: set[Path] = set()
    for pattern in patterns:
        for path in _expand(pattern):
            if path.is_file() and path.suffix == ".py" and path.name.startswith("test_"):
                seen.add(path)
            elif path.is_dir():
                for child in sorted(path.rglob("test_*.py")):
                    seen.add(child)
    return sorted(seen)


def _frontend_test_paths(patterns: list[str]) -> list[Path]:
    seen: set[Path] = set()
    for pattern in patterns:
        for path in _expand(pattern):
            if path.is_file():
                if ".test." in path.name:
                    seen.add(path)
            elif path.is_dir():
                for child in path.rglob("*"):
                    if child.is_file() and (
                        child.name.endswith((".test.ts", ".test.tsx", ".test.js", ".test.jsx"))
                    ):
                        seen.add(child)
    return sorted(seen)


def _run(cmd: list[str], cwd: Path) -> int:
    print(f"$ ({cwd.relative_to(REPO_ROOT)}) {' '.join(cmd)}")
    return subprocess.run(cmd, cwd=cwd, check=False).returncode


def cmd_test(args: argparse.Namespace) -> int:
    manifests = {m.id: m for m in load_manifests()}
    if args.module not in manifests:
        print(f"unknown module {args.module!r}; known: {', '.join(sorted(manifests))}")
        return 2
    manifest = manifests[args.module]
    explicit = args.backend or args.frontend
    run_backend = args.backend or not explicit
    run_frontend = args.frontend or not explicit
    ran_any = False
    rc = 0
    if run_backend:
        tests = _expand_test_paths(manifest.paths.get("backend_tests", []))
        if tests:
            ran_any = True
            orchestrator = REPO_ROOT / "apps" / "orchestrator"
            try:
                rel = [str(p.relative_to(orchestrator)) for p in tests]
            except ValueError:
                print(
                    f"{manifest.id}: backend tests must live under apps/orchestrator",
                    file=sys.stderr,
                )
                return 2
            venv_pytest = orchestrator / ".venv" / "bin" / "pytest"
            cmd = (
                [str(venv_pytest), "-q", *rel]
                if venv_pytest.is_file()
                else ["uv", "run", "--extra", "dev", "pytest", "-q", *rel]
            )
            rc |= _run(cmd, orchestrator)
        else:
            print(f"{manifest.id}: no backend tests match manifest patterns", file=sys.stderr)
            if args.backend:
                rc = 1
    if run_frontend:
        tests = _frontend_test_paths(manifest.paths.get("frontend", []))
        if tests:
            ran_any = True
            rel = [str(p.relative_to(REPO_ROOT)) for p in tests]
            vitest = REPO_ROOT / "node_modules" / ".bin" / "vitest"
            cmd = (
                [str(vitest), "run", *rel]
                if vitest.is_file()
                else ["npx", "vitest", "run", *rel]
            )
            rc |= _run(cmd, REPO_ROOT)
        else:
            print(f"{manifest.id}: no frontend tests under module paths", file=sys.stderr)
            if args.frontend:
                rc = 1
    if not ran_any and not explicit:
        print(f"{manifest.id}: nothing to run")
    return rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("list", help="list modules")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("graph", help="print module dependencies")
    p.set_defaults(func=cmd_graph)
    p = sub.add_parser("validate", help="validate manifests, descriptors, paths, docs")
    p.set_defaults(func=cmd_validate)
    p = sub.add_parser("generate", help="write generated registry/docs files")
    p.add_argument("--check", action="store_true", help="fail if files would change")
    p.set_defaults(func=cmd_generate)
    p = sub.add_parser("check", help="validate + check generated files up to date")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("test", help="run tests scoped to one module")
    p.add_argument("module")
    p.add_argument("--backend", action="store_true")
    p.add_argument("--frontend", action="store_true")
    p.set_defaults(func=cmd_test)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
