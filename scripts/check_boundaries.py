#!/usr/bin/env python3
"""Enforce Potaeto's module boundaries for backend Python and frontend TS.

Rules (all machine-checked):

Backend (apps/orchestrator/app):
* Kernel files may import a module only through its public API root
  (``from app.modules.<id> import Name``); deep imports are violations.
* Module files may import the kernel freely, their own code freely, and another
  module only when the dependency is declared in ``depends_on`` AND the import
  goes through the dependency's public API root (``__init__.py`` ``__all__``).
* ``app.main`` is never importable by a module or another kernel file.

Frontend (src):
* Module files are those matched by a manifest's ``paths.frontend``; platform
  files are listed in ``architecture.toml``; everything else is shell.
* Platform may import only platform (+ external packages).
* Shell (the composition root) may import platform, shell, and modules.
* A module may import platform, itself, and a declared
  ``frontend_depends_on`` module only through a file listed in that
  dependency's ``frontend_public`` (normally its ``index.ts``).
* Tests are excluded (they are allowed to reach into their subject).
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
APP_DIR = REPO_ROOT / "apps" / "orchestrator" / "app"


@dataclass
class Manifest:
    id: str
    data: dict[str, Any]

    @property
    def paths(self) -> dict[str, list[str]]:
        raw = self.data.get("paths", {})
        return {k: list(v) for k, v in raw.items() if isinstance(v, list)}

    @property
    def backend_depends(self) -> list[str]:
        return list(self.data.get("depends_on", []))

    @property
    def frontend_depends(self) -> list[str]:
        return list(self.data.get("frontend_depends_on", []))


def load_manifests() -> dict[str, Manifest]:
    manifests: dict[str, Manifest] = {}
    for path in sorted((REPO_ROOT / "modules").glob("*/module.toml")):
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        manifests[str(data["id"])] = Manifest(id=str(data["id"]), data=data)
    return manifests


def load_architecture() -> dict[str, Any]:
    with (REPO_ROOT / "architecture.toml").open("rb") as handle:
        return tomllib.load(handle)


def matches_pattern(rel: str, pattern: str) -> bool:
    pattern = pattern.rstrip("/")
    if not pattern:
        return False
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(rel, pattern)
    return rel == pattern or rel.startswith(pattern + "/")


def matches_any(rel: str, patterns: list[str]) -> bool:
    return any(matches_pattern(rel, pattern) for pattern in patterns)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


def _public_names(module_dir: Path) -> set[str] | None:
    init = module_dir / "__init__.py"
    if not init.is_file():
        return None
    tree = ast.parse(init.read_text(encoding="utf-8"))
    for node in tree.body:
        value = None
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
                value = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            value = node.value
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            names: set[str] = set()
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value)
            return names
    return None


def _submodule_names(module_dir: Path) -> set[str]:
    names: set[str] = set()
    for child in module_dir.iterdir():
        if child.name in {"__pycache__", "__init__.py", "module.py"}:
            continue
        if child.is_dir():
            names.add(child.name)
        elif child.suffix == ".py":
            names.add(child.stem)
    names.add("module")
    return names


def check_backend(manifests: dict[str, Manifest], arch: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    module_dirs = {mid: APP_DIR / "modules" / mid for mid in manifests}
    public: dict[str, set[str] | None] = {
        mid: _public_names(directory) for mid, directory in module_dirs.items()
    }
    submodules = {
        mid: _submodule_names(directory) for mid, directory in module_dirs.items()
    }
    composition = set(arch.get("backend", {}).get("composition", []))

    for py in sorted(APP_DIR.rglob("*.py")):
        if "__pycache__" in py.parts or (
            py.name == "__init__.py" and len(py.relative_to(APP_DIR).parts) <= 1
        ):
            continue
        rel_repo = py.relative_to(REPO_ROOT).as_posix()
        parts = py.relative_to(APP_DIR).parts
        source_module = parts[1] if len(parts) >= 3 and parts[0] == "modules" else None
        if source_module not in manifests and source_module is not None:
            errors.append(f"backend: {rel_repo}: file is under app/modules but no module manifest")
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        package_parts = list(py.relative_to(APP_DIR).parts[:-1])
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    up = node.level - 1
                    if up > len(package_parts):
                        errors.append(
                            f"backend: {rel_repo}:{node.lineno}: relative import escapes app/"
                        )
                        continue
                    base = package_parts[: len(package_parts) - up] if up else package_parts
                    if node.module:
                        base = base + node.module.split(".")
                    target = "app." + ".".join(base) if base else "app"
                    targets = [(target, [a.name for a in node.names], node.lineno)]
                elif node.module:
                    targets = [(node.module, [a.name for a in node.names], node.lineno)]
                else:
                    continue
            elif isinstance(node, ast.Import):
                targets = [(a.name, [], node.lineno) for a in node.names]
            elif isinstance(node, ast.Call):
                func = node.func
                name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute) else ""
                )
                if (
                    name in {"__import__", "import_module"}
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith(("app.modules", "app.main"))
                    and rel_repo not in composition
                ):
                    errors.append(
                        f"backend: {rel_repo}:{node.lineno}: dynamic import of "
                        f"{node.args[0].value!r} bypasses module boundaries"
                    )
                continue
            else:
                continue
            for target, imported, line in targets:
                if target == "app":
                    bad_names = sorted(set(imported) & {"main", "modules"})
                    if bad_names:
                        errors.append(
                            f"backend: {rel_repo}:{line}: import composition/modules "
                            f"via public package paths, not from app import {bad_names}"
                        )
                    continue
                if not target.startswith("app."):
                    continue
                if target == "app.main" or target.startswith("app.main."):
                    errors.append(
                        f"backend: {rel_repo}:{line}: imports composition root {target}"
                    )
                    continue
                if source_module is None and rel_repo in composition:
                    # Composition roots (main, cli, module_system) discover and
                    # manage modules; they are exempt from import rules.
                    continue
                if target == "app.modules":
                    errors.append(
                        f"backend: {rel_repo}:{line}: import modules via "
                        f"app.modules.<id> public API, not from app.modules import ..."
                    )
                    continue
                if not target.startswith("app.modules."):
                    continue
                segs = target.split(".")
                if len(segs) < 3:
                    errors.append(
                        f"backend: {rel_repo}:{line}: import modules via app.modules.<id> public API"
                    )
                    continue
                dest = segs[2]
                if dest not in manifests:
                    errors.append(
                        f"backend: {rel_repo}:{line}: unknown module {dest!r} in {target}"
                    )
                    continue
                deep = len(segs) > 3
                if source_module is None:
                    # Kernel may consume a module's public root only. The
                    # composition root is allowed to import anything.
                    if rel_repo in composition:
                        continue
                    if deep:
                        errors.append(
                            f"backend: {rel_repo}:{line}: kernel deep-imports "
                            f"{target}; import from app.modules.{dest} instead"
                        )
                        continue
                    leaked = [name for name in imported if name in submodules.get(dest, set())]
                    if leaked:
                        errors.append(
                            f"backend: {rel_repo}:{line}: kernel imports submodule(s) "
                            f"{leaked} from app.modules.{dest}; use a public symbol"
                        )
                        continue
                    allowed = public.get(dest)
                    if allowed is None:
                        errors.append(
                            f"backend: {rel_repo}:{line}: module {dest!r} has no "
                            "__all__ public API"
                        )
                        continue
                    missing = [name for name in imported if name not in allowed]
                    if missing:
                        errors.append(
                            f"backend: {rel_repo}:{line}: kernel imports non-public "
                            f"symbol(s) {missing} from app.modules.{dest}"
                        )
                else:
                    if dest == source_module:
                        continue
                    if dest not in manifests[source_module].backend_depends:
                        errors.append(
                            f"backend: {rel_repo}:{line}: module {source_module!r} "
                            f"imports undeclared dependency {dest!r} ({target})"
                        )
                        continue
                    if deep:
                        errors.append(
                            f"backend: {rel_repo}:{line}: module {source_module!r} "
                            f"deep-imports {target}; import from app.modules.{dest}"
                        )
                        continue
                    leaked = [name for name in imported if name in submodules.get(dest, set())]
                    if leaked:
                        errors.append(
                            f"backend: {rel_repo}:{line}: module {source_module!r} "
                            f"imports submodule(s) {leaked} from {dest!r}"
                        )
                        continue
                    allowed = public.get(dest)
                    if allowed is None:
                        errors.append(
                            f"backend: {rel_repo}:{line}: dependency {dest!r} has no "
                            "__all__ public API"
                        )
                        continue
                    missing = [name for name in imported if name not in allowed]
                    if missing:
                        errors.append(
                            f"backend: {rel_repo}:{line}: module {source_module!r} "
                            f"imports non-public symbol(s) {missing} from {dest!r}"
                        )
    return errors


# ---------------------------------------------------------------------------
# Frontend
# ---------------------------------------------------------------------------

_TS_IMPORT_RE = re.compile(
    r"""(?:from\s+|import\s*\(\s*|import\s+|require\s*\(\s*)['"`]([^'"`]+)['"`]"""
)


def _module_frontend_owner(rel_repo: str, manifests: dict[str, Manifest]) -> str | None:
    for mid, manifest in sorted(
        manifests.items(), key=lambda item: -sum(len(p) for p in item[1].paths.get("frontend", []))
    ):
        if matches_any(rel_repo, manifest.paths.get("frontend", [])):
            return mid
    return None


def _resolve_frontend_import(source: Path, spec: str) -> Path | None:
    src_root = SRC_DIR.resolve()
    if spec.startswith("@/"):
        base = (SRC_DIR / spec[2:]).resolve()
    elif spec.startswith("."):
        base = (source.parent / spec).resolve()
    else:
        return None
    try:
        base.relative_to(src_root)
    except ValueError:
        return None
    candidates = [
        base,
        base.with_suffix(".ts"),
        base.with_suffix(".tsx"),
        base / "index.ts",
        base / "index.tsx",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return base


def check_frontend(manifests: dict[str, Manifest], arch: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    platform_patterns = list(arch.get("frontend", {}).get("platform", []))
    public_files: dict[str, list[str]] = {}
    for mid, manifest in manifests.items():
        expanded: list[str] = []
        for pattern in manifest.paths.get("frontend_public", []):
            for path in REPO_ROOT.glob(pattern):
                expanded.append(path.resolve().as_posix())
        public_files[mid] = expanded

    def classify(rel_repo: str) -> tuple[str, str | None]:
        owner = _module_frontend_owner(rel_repo, manifests)
        if owner is not None:
            return "module", owner
        if matches_any(rel_repo, platform_patterns):
            return "platform", None
        return "shell", None

    files = [
        p
        for p in sorted(SRC_DIR.rglob("*"))
        if p.is_file()
        and p.suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}
        and ".test." not in p.name
        and ".d.ts" not in p.name
        and "node_modules" not in p.parts
    ]
    for file in files:
        rel_repo = file.relative_to(REPO_ROOT).as_posix()
        source_layer, source_module = classify(rel_repo)
        text = file.read_text(encoding="utf-8", errors="ignore")
        for match in _TS_IMPORT_RE.finditer(text):
            spec = match.group(1)
            resolved = _resolve_frontend_import(file, spec)
            if resolved is None:
                if spec.startswith(("@/", ".")):
                    line = text.count("\n", 0, match.start()) + 1
                    errors.append(
                        f"frontend: {rel_repo}:{line}: import escapes src or cannot "
                        f"resolve: {spec}"
                    )
                continue
            try:
                target_rel = resolved.relative_to(REPO_ROOT.resolve()).as_posix()
            except ValueError:
                continue
            if not target_rel.startswith("src/"):
                continue
            target_layer, target_module = classify(target_rel)
            line = text.count("\n", 0, match.start()) + 1
            if source_layer == "platform":
                if target_layer != "platform":
                    errors.append(
                        f"frontend: {rel_repo}:{line}: platform imports "
                        f"{target_layer} {target_rel} ({spec})"
                    )
            elif source_layer == "module":
                if target_layer == "platform" or (
                    target_layer == "module" and target_module == source_module
                ):
                    continue
                if target_layer == "shell":
                    errors.append(
                        f"frontend: {rel_repo}:{line}: module {source_module!r} "
                        f"imports shell {target_rel} ({spec})"
                    )
                    continue
                if target_module not in manifests[source_module].frontend_depends:
                    errors.append(
                        f"frontend: {rel_repo}:{line}: module {source_module!r} "
                        f"imports undeclared frontend dependency {target_module!r} ({spec})"
                    )
                    continue
                if resolved.resolve().as_posix() not in public_files.get(target_module, []):
                    errors.append(
                        f"frontend: {rel_repo}:{line}: module {source_module!r} must "
                        f"import {target_module!r} through its frontend_public entry "
                        f"(got {spec} -> {target_rel})"
                    )
            # shell may compose anything
    return errors



def _validate_architecture(
    manifests: dict[str, Manifest], arch: dict[str, Any]
) -> list[str]:
    """Fail loudly when layer config is missing, typo'd, or overlapping."""
    errors: list[str] = []
    if arch.get("schema") != 1:
        errors.append("architecture.toml: schema must be 1")
    backend = arch.get("backend")
    if not isinstance(backend, dict):
        errors.append("architecture.toml: missing [backend] table")
        backend = {}
    composition = backend.get("composition", [])
    if not isinstance(composition, list) or not all(
        isinstance(item, str) for item in composition
    ):
        errors.append("architecture.toml: backend.composition must be a list of paths")
    else:
        for rel in composition:
            if not (REPO_ROOT / rel).is_file():
                errors.append(
                    f"architecture.toml: composition path does not exist: {rel}"
                )
    frontend = arch.get("frontend")
    if not isinstance(frontend, dict):
        errors.append("architecture.toml: missing [frontend] table")
        return errors
    platform = frontend.get("platform")
    if not isinstance(platform, list) or not platform or not all(
        isinstance(item, str) for item in platform
    ):
        errors.append("architecture.toml: frontend.platform must be a non-empty path list")
        return errors
    src_files = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in SRC_DIR.rglob("*")
        if p.is_file() and p.suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}
    ]
    for pattern in platform:
        if not any(matches_pattern(rel, pattern) for rel in src_files):
            errors.append(
                f"architecture.toml: platform pattern matches no files: {pattern}"
            )
    for mid, manifest in manifests.items():
        for module_pattern in manifest.paths.get("frontend", []):
            mbase = module_pattern.rstrip("/").split("*", 1)[0].rstrip("/")
            for platform_pattern in platform:
                pbase = platform_pattern.rstrip("/").split("*", 1)[0].rstrip("/")
                if not mbase or not pbase:
                    continue
                if (
                    mbase == pbase
                    or mbase.startswith(pbase + "/")
                    or pbase.startswith(mbase + "/")
                ):
                    errors.append(
                        f"architecture.toml: module {mid!r} frontend path "
                        f"{module_pattern!r} overlaps platform {platform_pattern!r}"
                    )
    return errors

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend-only", action="store_true")
    parser.add_argument("--frontend-only", action="store_true")
    parser.add_argument("--stats", action="store_true")
    args = parser.parse_args(argv)

    manifests = load_manifests()
    arch = load_architecture()
    errors: list[str] = []
    errors += _validate_architecture(manifests, arch)
    if not args.frontend_only:
        errors += check_backend(manifests, arch)
    if not args.backend_only:
        errors += check_frontend(manifests, arch)
    if errors:
        print(f"boundaries: {len(errors)} violation(s)")
        for error in errors:
            print(f"  - {error}")
        return 1
    print(
        "boundaries: OK "
        f"({len(manifests)} backend modules, frontend layers enforced)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
