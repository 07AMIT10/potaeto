#!/usr/bin/env python3
"""Write one host sample to ``host.db``.

Thin wrapper for the systemd timer in ``deploy/potaeto-host.timer``. The real
work lives in ``app.modules.telemetry.host_sample``; this script only makes that module
importable when it is launched by absolute path from outside the app tree.
"""

from __future__ import annotations

import sys
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "orchestrator"
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

# Imported after the path setup above so the wrapper works from any directory.
from app.modules.telemetry.host_sample import main

if __name__ == "__main__":
    raise SystemExit(main())
