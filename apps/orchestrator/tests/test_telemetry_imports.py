"""Import order: telemetry parsing must not drag in the hardware bridges.

``app.telemetry.normalize`` used to import its pressure helper from
``app.hardware.telemetry``. Importing that module executes
``app/hardware/__init__.py``, which imports the serial and BLE bridges, and both
bridges import ``app.telemetry.normalize`` -- so importing the normalizer first
raised ``ImportError`` on a partially initialized module. The pressure helpers
now live in the transport-agnostic :mod:`app.telemetry.pressure`, and
:mod:`app.hardware.telemetry` merely re-exports them.
"""

import importlib
import subprocess
import sys
from pathlib import Path

# Order matters: the normalizer must import cleanly before any hardware module.
# ``importlib`` keeps that sequence explicit instead of letting a plain import
# block get sorted into the hardware-first order that triggered the cycle.
telemetry_normalize = importlib.import_module("app.telemetry.normalize")
arduino = importlib.import_module("app.hardware.arduino")
ble_bridge = importlib.import_module("app.hardware.ble_bridge")
hardware_telemetry = importlib.import_module("app.hardware.telemetry")
telemetry_pressure = importlib.import_module("app.telemetry.pressure")

ORCHESTRATOR_DIR = Path(__file__).resolve().parents[1]


def test_normalizer_imports_before_hardware_bridges():
    """The import order above is the regression; it must succeed."""
    assert telemetry_normalize.canonicalize_sample is not None
    assert telemetry_pressure.normalize_pressure_hpa(92.0) == 920.0
    assert arduino.ArduinoBridge is not None
    assert ble_bridge.BleBridge is not None


def test_hardware_telemetry_reexports_the_same_helpers():
    """``app.hardware.telemetry`` is a compatibility alias, not a copy."""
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
        "import app.telemetry.normalize\n"
        "import app.hardware.arduino\n"
        "import app.hardware.ble_bridge\n"
        "import app.hardware.telemetry\n"
        "import app.telemetry.pressure\n"
        "assert app.telemetry.pressure.normalize_pressure_hpa(92.0) == 920.0\n"
        "assert (\n"
        "    app.hardware.telemetry.normalize_pressure_hpa\n"
        "    is app.telemetry.pressure.normalize_pressure_hpa\n"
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
