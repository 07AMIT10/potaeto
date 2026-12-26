"""Import order: telemetry parsing must not drag in the hardware bridges.

``app.modules.telemetry.normalize`` used to import its pressure helper from
``app.modules.hardware.telemetry``. Importing that module executes
``app/hardware/__init__.py``, which imports the serial and BLE bridges, and both
bridges import ``app.modules.telemetry.normalize`` -- so importing the normalizer first
raised ``ImportError`` on a partially initialized module. The pressure helpers
now live in the transport-agnostic :mod:`app.modules.telemetry.pressure`, and
:mod:`app.modules.hardware.telemetry` merely re-exports them.
"""

import importlib
import subprocess
import sys
from pathlib import Path

# Order matters: the normalizer must import cleanly before any hardware module.
# ``importlib`` keeps that sequence explicit instead of letting a plain import
# block get sorted into the hardware-first order that triggered the cycle.
telemetry_normalize = importlib.import_module("app.modules.telemetry.normalize")
arduino = importlib.import_module("app.modules.hardware.arduino")
ble_bridge = importlib.import_module("app.modules.hardware.ble_bridge")
hardware_telemetry = importlib.import_module("app.modules.hardware.telemetry")
telemetry_pressure = importlib.import_module("app.modules.telemetry.pressure")

ORCHESTRATOR_DIR = Path(__file__).resolve().parents[1]


def test_normalizer_imports_before_hardware_bridges():
    """The import order above is the regression; it must succeed."""
    assert telemetry_normalize.canonicalize_sample is not None
    assert telemetry_pressure.normalize_pressure_hpa(92.0) == 920.0
    assert arduino.ArduinoBridge is not None
    assert ble_bridge.BleBridge is not None


def test_hardware_telemetry_reexports_the_same_helpers():
    """``app.modules.hardware.telemetry`` is a compatibility alias, not a copy."""
    assert (
        hardware_telemetry.normalize_pressure_hpa
        is telemetry_pressure.normalize_pressure_hpa
    )
    assert (
        hardware_telemetry.normalize_pressure_fields
        is telemetry_pressure.normalize_pressure_fields
    )


def test_clean_process_import_order():
    """Repeat the import order in a fresh interpreter, free of pytest's cache."""
    script = (
        "import app.modules.telemetry.normalize\n"
        "import app.modules.hardware.arduino\n"
        "import app.modules.hardware.ble_bridge\n"
        "import app.modules.hardware.telemetry\n"
        "import app.modules.telemetry.pressure\n"
        "assert app.modules.telemetry.pressure.normalize_pressure_hpa(92.0) == 920.0\n"
        "assert (\n"
        "    app.modules.hardware.telemetry.normalize_pressure_hpa\n"
        "    is app.modules.telemetry.pressure.normalize_pressure_hpa\n"
        ")\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ORCHESTRATOR_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
