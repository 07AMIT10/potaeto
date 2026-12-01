"""Resolve where the telemetry stores live.

``telemetry.db`` (sensor frames plus rollups) and ``host.db`` (host metrics) sit
next to the core database by default, so one backup of the app's directory
captures every store. Operators can move either file with an env setting; the
writer, the history readers, and the patterns service all resolve through this
one function so they never disagree about a path.
"""

from __future__ import annotations

from pathlib import Path

#: Filenames used when the setting is unset.
TELEMETRY_DB_FILENAME = "telemetry.db"
HOST_DB_FILENAME = "host.db"


def resolve_telemetry_paths(
    db_path: str | Path,
    telemetry_db_path: str | Path | None = None,
    host_db_path: str | Path | None = None,
) -> tuple[Path, Path]:
    """Return ``(telemetry.db, host.db)`` for a core database at ``db_path``.

    An unset (``None`` or empty) override defaults to the core database's parent
    directory, matching the single-directory layout the backup script assumes.
    Paths are expanded but not resolved, so a relative ``POTAETO_DB_PATH`` keeps
    resolving against the process working directory.
    """
    base_dir = Path(db_path).expanduser().parent
    telemetry = (
        Path(telemetry_db_path).expanduser()
        if telemetry_db_path
        else base_dir / TELEMETRY_DB_FILENAME
    )
    host = (
        Path(host_db_path).expanduser()
        if host_db_path
        else base_dir / HOST_DB_FILENAME
    )
    return telemetry, host
