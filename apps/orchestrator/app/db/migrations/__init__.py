"""SQL migration files and discovery for the Potaeto core database.

Two migration streams share one ordered runner:

* **Baseline migrations** — plain ``NNNN_description.sql`` files in this
  package, tracked in ``schema_version`` by integer version. These are the
  historical Release 1–5 schema (``0001``–``0034``) and are applied first.
* **Module migrations** — ``<module>/migrations/NNNN_description.sql`` under
  ``app/modules``, tracked per module in ``module_migrations`` by
  ``(module, version)``. Each module owns its own version sequence, so two
  modules adding migrations never collide or contend for a global number.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent
MODULES_DIR = MIGRATIONS_DIR.parent.parent / "modules"


@dataclass(frozen=True)
class Migration:
    version: int
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


@dataclass(frozen=True)
class ModuleMigration:
    module: str
    version: int
    name: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Return the baseline migration files ordered by version."""
    migrations: list[Migration] = []
    for path in sorted(directory.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        migrations.append(Migration(version=int(path.name.split("_", 1)[0]), path=path))
    return migrations


def discover_module_migrations(modules_dir: Path = MODULES_DIR) -> list[ModuleMigration]:
    """Return module-owned migrations in deterministic ``(module, version)`` order.

    Module migrations are data files under ``app/modules/<id>/migrations``.
    They are discovered from disk (not by importing module code) so the
    database layer never depends on module implementations. Duplicate versions
    inside one module raise immediately instead of silently skipping a file.
    """
    migrations: list[ModuleMigration] = []
    if not modules_dir.is_dir():
        return migrations
    for module_dir in sorted(p for p in modules_dir.iterdir() if p.is_dir()):
        if module_dir.name.startswith("_") or module_dir.name == "__pycache__":
            continue
        migration_dir = module_dir / "migrations"
        if not migration_dir.is_dir():
            continue
        seen: set[int] = set()
        for path in sorted(migration_dir.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version in seen:
                raise ValueError(
                    f"duplicate migration version {version} in module {module_dir.name!r}"
                )
            seen.add(version)
            migrations.append(
                ModuleMigration(
                    module=module_dir.name,
                    version=version,
                    name=path.name,
                    path=path,
                )
            )
    return migrations


__all__ = [
    "MIGRATIONS_DIR",
    "MODULES_DIR",
    "Migration",
    "ModuleMigration",
    "discover_migrations",
    "discover_module_migrations",
]
