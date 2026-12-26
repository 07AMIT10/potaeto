"""stdio entrypoint: ``python -m app.modules.mcp.stdio``.

stdout is reserved for MCP JSON-RPC messages; all logging goes to stderr.
"""

from __future__ import annotations

import logging
import sys

from app.modules.mcp.config import load_settings
from app.modules.mcp.server import build_server


def main() -> int:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="potaeto-mcp %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load_settings(transport="stdio")
        server = build_server(settings)
    except Exception as exc:  # noqa: BLE001 - startup failure goes to stderr
        print(f"potaeto-mcp stdio failed to start: {exc}", file=sys.stderr)
        return 2
    server.run("stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
