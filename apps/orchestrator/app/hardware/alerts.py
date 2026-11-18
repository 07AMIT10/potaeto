"""Environmental Anomaly and Alerts Manager with EMA smoothing and hysteresis.

Monitors ambient temperature, sound levels, and host CPU temperatures, applying
exponential moving average smoothing (alpha=0.25) and hysteresis bands to eliminate
flickering around threshold boundaries.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Alert condition specifications
# (metric_key, alert_key, trigger_fn, recover_fn, threshold_display, default_level, message_tpl)
ALPHA = 0.25

# Threshold constants
TEMP_HIGH_TRIGGER = 29.5
TEMP_HIGH_RECOVER = 29.0
TEMP_LOW_TRIGGER = 15.0
TEMP_LOW_RECOVER = 15.5
SOUND_SPIKE_TRIGGER = 78.0
SOUND_SPIKE_RECOVER = 75.0
CPU_TEMP_TRIGGER = 82.0
CPU_TEMP_RECOVER = 79.0


def _first_present(data: dict[str, Any], *keys: str) -> Any:
    """Return the first non-None value among aliases (0 is a valid reading)."""
    for key in keys:
        value = data.get(key)
        if value is not None:
            return value
    return None


class EnvironmentalAlert(BaseModel):
    id: str
    metric: str
    level: str = Field(description="warning or critical")
    message: str
    value: float
    threshold: float
    triggered_at: str
    active: bool = True


class EnvironmentalAlertManager:
    """Tracks sensor telemetry, applies EMA smoothing, and fires hysteresis-governed alerts."""

    def __init__(self, alpha: float = ALPHA) -> None:
        self.alpha = alpha
        self.smoothed: dict[str, float] = {}
        self._active_alerts: dict[str, EnvironmentalAlert] = {}
        self._history: list[EnvironmentalAlert] = []

    def reset(self) -> None:
        """Reset smoothed values and alert states (e.g. for testing)."""
        self.smoothed.clear()
        self._active_alerts.clear()
        self._history.clear()

    def update(self, sensor_data: dict[str, Any]) -> list[EnvironmentalAlert]:
        """Update sensor measurements with EMA smoothing and evaluate alert conditions."""
        now_str = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1. Update EMA for available metrics
        for key in ("temperature", "sound", "cpu_temp"):
            val = sensor_data.get(key)
            if val is not None:
                try:
                    fval = float(val)
                    if key not in self.smoothed:
                        self.smoothed[key] = fval
                    else:
                        self.smoothed[key] = round(
                            self.alpha * fval + (1.0 - self.alpha) * self.smoothed[key],
                            3,
                        )
                except (ValueError, TypeError):
                    continue

        # 2. Evaluate High Ambient Temperature (> 29.5°C, recover <= 29.0°C)
        if "temperature" in self.smoothed:
            curr_temp = self.smoothed["temperature"]
            alert_key = "temp_high"
            if curr_temp > TEMP_HIGH_TRIGGER:
                lvl = "critical" if curr_temp >= 35.0 else "warning"
                alert = EnvironmentalAlert(
                    id=f"{alert_key}_{int(datetime.now(UTC).timestamp())}",
                    metric="temperature",
                    level=lvl,
                    message=f"High ambient temperature detected: {curr_temp:.1f}°C (threshold: {TEMP_HIGH_TRIGGER}°C)",
                    value=curr_temp,
                    threshold=TEMP_HIGH_TRIGGER,
                    triggered_at=now_str,
                    active=True,
                )
                self._active_alerts[alert_key] = alert
                self._record_history(alert)
            elif curr_temp <= TEMP_HIGH_RECOVER and alert_key in self._active_alerts:
                prev = self._active_alerts.pop(alert_key)
                prev.active = False
                logger.info("Temperature recovered to %s°C, cleared %s", curr_temp, alert_key)

            # 3. Evaluate Low Ambient Temperature (< 15.0°C, recover >= 15.5°C)
            alert_low_key = "temp_low"
            if curr_temp < TEMP_LOW_TRIGGER:
                alert = EnvironmentalAlert(
                    id=f"{alert_low_key}_{int(datetime.now(UTC).timestamp())}",
                    metric="temperature",
                    level="warning",
                    message=f"Low ambient temperature detected: {curr_temp:.1f}°C (threshold: {TEMP_LOW_TRIGGER}°C)",
                    value=curr_temp,
                    threshold=TEMP_LOW_TRIGGER,
                    triggered_at=now_str,
                    active=True,
                )
                self._active_alerts[alert_low_key] = alert
                self._record_history(alert)
            elif curr_temp >= TEMP_LOW_RECOVER and alert_low_key in self._active_alerts:
                prev = self._active_alerts.pop(alert_low_key)
                prev.active = False
                logger.info("Temperature recovered to %s°C, cleared %s", curr_temp, alert_low_key)

        # 4. Evaluate Sound Spike (> 78 dB, recover <= 75 dB)
        if "sound" in self.smoothed:
            curr_sound = self.smoothed["sound"]
            alert_snd_key = "sound_spike"
            if curr_sound > SOUND_SPIKE_TRIGGER:
                alert = EnvironmentalAlert(
                    id=f"{alert_snd_key}_{int(datetime.now(UTC).timestamp())}",
                    metric="sound",
                    level="warning",
                    message=f"Acoustic anomaly / sound spike detected: {curr_sound:.1f} dB (threshold: {SOUND_SPIKE_TRIGGER} dB)",
                    value=curr_sound,
                    threshold=SOUND_SPIKE_TRIGGER,
                    triggered_at=now_str,
                    active=True,
                )
                self._active_alerts[alert_snd_key] = alert
                self._record_history(alert)
            elif curr_sound <= SOUND_SPIKE_RECOVER and alert_snd_key in self._active_alerts:
                prev = self._active_alerts.pop(alert_snd_key)
                prev.active = False
                logger.info("Sound level recovered to %s dB, cleared %s", curr_sound, alert_snd_key)

        # 5. Evaluate Host CPU Temperature (> 82.0°C, recover <= 79.0°C)
        if "cpu_temp" in self.smoothed:
            curr_cpu = self.smoothed["cpu_temp"]
            alert_cpu_key = "cpu_temp_high"
            if curr_cpu > CPU_TEMP_TRIGGER:
                alert = EnvironmentalAlert(
                    id=f"{alert_cpu_key}_{int(datetime.now(UTC).timestamp())}",
                    metric="cpu_temp",
                    level="critical",
                    message=f"Critical host CPU temperature detected: {curr_cpu:.1f}°C (threshold: {CPU_TEMP_TRIGGER}°C)",
                    value=curr_cpu,
                    threshold=CPU_TEMP_TRIGGER,
                    triggered_at=now_str,
                    active=True,
                )
                self._active_alerts[alert_cpu_key] = alert
                self._record_history(alert)
            elif curr_cpu <= CPU_TEMP_RECOVER and alert_cpu_key in self._active_alerts:
                prev = self._active_alerts.pop(alert_cpu_key)
                prev.active = False
                logger.info("Host CPU temperature recovered to %s°C, cleared %s", curr_cpu, alert_cpu_key)

        return list(self._active_alerts.values())

    def check_telemetry(
        self,
        telemetry: dict[str, Any] | None = None,
        cpu_temp: float | None = None,
    ) -> list[EnvironmentalAlert]:
        """Convenience method to check a telemetry dictionary and host CPU temperature."""
        sensor_data: dict[str, Any] = {}
        if telemetry:
            temp = _first_present(telemetry, "temperature", "temp", "tempC")
            if temp is not None:
                sensor_data["temperature"] = temp
            snd = _first_present(telemetry, "sound", "snd")
            if snd is not None:
                sensor_data["sound"] = snd

        if cpu_temp is not None:
            sensor_data["cpu_temp"] = cpu_temp

        return self.update(sensor_data)

    def get_active_alerts(self) -> list[EnvironmentalAlert]:
        """Return all currently active alerts."""
        return list(self._active_alerts.values())

    def get_history(self, limit: int = 50) -> list[EnvironmentalAlert]:
        """Return historical alert events (most recent first)."""
        return list(reversed(self._history[-limit:]))

    def get_smoothed_values(self) -> dict[str, float]:
        """Return current EMA smoothed values."""
        return {k: round(v, 2) for k, v in self.smoothed.items()}

    def _record_history(self, alert: EnvironmentalAlert) -> None:
        # Avoid flood if identical alert is repeatedly refreshed
        if self._history and self._history[-1].message == alert.message:
            return
        self._history.append(alert)
        if len(self._history) > 200:
            self._history.pop(0)


# Global singleton instance
_GLOBAL_ALERT_MANAGER: EnvironmentalAlertManager | None = None


def get_alert_manager() -> EnvironmentalAlertManager:
    """Return the shared EnvironmentalAlertManager instance."""
    global _GLOBAL_ALERT_MANAGER
    if _GLOBAL_ALERT_MANAGER is None:
        _GLOBAL_ALERT_MANAGER = EnvironmentalAlertManager()
    return _GLOBAL_ALERT_MANAGER


__all__ = [
    "ALPHA",
    "CPU_TEMP_RECOVER",
    "CPU_TEMP_TRIGGER",
    "EnvironmentalAlert",
    "EnvironmentalAlertManager",
    "SOUND_SPIKE_RECOVER",
    "SOUND_SPIKE_TRIGGER",
    "TEMP_HIGH_RECOVER",
    "TEMP_HIGH_TRIGGER",
    "TEMP_LOW_RECOVER",
    "TEMP_LOW_TRIGGER",
    "get_alert_manager",
]
