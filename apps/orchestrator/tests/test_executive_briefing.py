"""Tests for Executive Briefings, Memory Gardening, and Environmental Alerts."""

from __future__ import annotations

import sqlite3
from typing import Any

from app.modules.hardware.alerts import (
    CPU_TEMP_RECOVER,
    CPU_TEMP_TRIGGER,
    EnvironmentalAlertManager,
    SOUND_SPIKE_RECOVER,
    SOUND_SPIKE_TRIGGER,
    TEMP_HIGH_RECOVER,
    TEMP_HIGH_TRIGGER,
    TEMP_LOW_RECOVER,
    TEMP_LOW_TRIGGER,
)
from app.modules.memory.executive import ExecutiveService


def test_alert_manager_ema_smoothing():
    manager = EnvironmentalAlertManager(alpha=0.25)

    # First reading initializes EMA
    manager.update({"temperature": 20.0})
    assert manager.smoothed["temperature"] == 20.0

    # Second reading applies 0.25 * 30.0 + 0.75 * 20.0 = 7.5 + 15.0 = 22.5
    manager.update({"temperature": 30.0})
    assert manager.smoothed["temperature"] == 22.5


def test_alert_manager_temperature_hysteresis():
    manager = EnvironmentalAlertManager(alpha=1.0)  # alpha=1.0 for exact step testing

    # Normal temperature
    alerts = manager.update({"temperature": 24.0})
    assert len(alerts) == 0

    # High temperature trigger (> 29.5°C)
    alerts = manager.update({"temperature": 30.0})
    assert len(alerts) == 1
    assert alerts[0].metric == "temperature"
    assert alerts[0].level == "warning"
    assert alerts[0].active is True

    # Drop slightly to 29.2°C (above recovery 29.0°C) -> alert must remain active due to hysteresis
    alerts = manager.update({"temperature": 29.2})
    assert len(alerts) == 1
    assert alerts[0].active is True

    # Drop to 28.9°C (<= 29.0°C) -> alert recovers and clears
    alerts = manager.update({"temperature": 28.9})
    assert len(alerts) == 0

    # Low temperature trigger (< 15.0°C)
    alerts = manager.update({"temperature": 14.0})
    assert len(alerts) == 1
    assert "Low ambient temperature" in alerts[0].message

    # Rise slightly to 15.2°C (< 15.5°C) -> remains active
    alerts = manager.update({"temperature": 15.2})
    assert len(alerts) == 1

    # Rise to 15.6°C (>= 15.5°C) -> recovers
    alerts = manager.update({"temperature": 15.6})
    assert len(alerts) == 0


def test_alert_manager_sound_and_cpu_hysteresis():
    manager = EnvironmentalAlertManager(alpha=1.0)

    # Sound spike trigger (> 78 dB)
    alerts = manager.update({"sound": 82.0})
    assert any(a.metric == "sound" for a in alerts)

    # Sound drops to 76 dB (> 75 dB recovery) -> still active
    alerts = manager.update({"sound": 76.0})
    assert any(a.metric == "sound" for a in alerts)

    # Sound drops to 74 dB (<= 75 dB) -> recovers
    alerts = manager.update({"sound": 74.0})
    assert not any(a.metric == "sound" for a in alerts)

    # Host CPU temperature trigger (> 82.0°C)
    alerts = manager.update({"cpu_temp": 85.0})
    assert any(a.metric == "cpu_temp" and a.level == "critical" for a in alerts)

    # Drops to 80°C (> 79°C recovery) -> still active
    alerts = manager.update({"cpu_temp": 80.0})
    assert any(a.metric == "cpu_temp" for a in alerts)

    # Drops to 78°C (<= 79°C) -> recovers
    alerts = manager.update({"cpu_temp": 78.0})
    assert not any(a.metric == "cpu_temp" for a in alerts)


def test_executive_briefing_generation(db):
    svc = ExecutiveService(db)
    result = svc.generate_morning_briefing(user_id="u_local", hours=24)

    assert "briefing" in result
    assert "generated_at" in result
    assert "vitals" in result
    assert "telemetry" in result
    assert "pending_approvals" in result
    assert "active_tasks" in result
    assert "high_importance_memories" in result
    assert "# Executive Morning Briefing" in result["briefing"]
    assert "## System Vitals" in result["briefing"]


def test_executive_gardening_transcripts(db):
    from app.db.repositories.messages import MessageRepo

    svc = ExecutiveService(db)
    msg_repo = MessageRepo(db)

    # Seed conversation and messages
    conv = msg_repo.ensure_conversation(user_id="u_local", entity_id="e_default")
    msg_repo.append(conv.id, "u_local", "user", "I prefer dark mode and Neovim.")
    msg_repo.append(conv.id, "u_local", "assistant", "We decided to deploy via Docker containers.")

    # Dry run test
    dry_res = svc.garden_transcripts(user_id="u_local", conversation_id=conv.id, dry_run=True)
    assert dry_res["status"] == "completed"
    assert dry_res["messages_processed"] == 2
    assert dry_res["candidates_extracted"] >= 2
    assert dry_res["memories_created_count"] == 0

    # Live run test
    live_res = svc.garden_transcripts(user_id="u_local", conversation_id=conv.id, dry_run=False)
    assert live_res["status"] == "completed"
    assert live_res["memories_created_count"] >= 1


def test_executive_api_endpoints(client, paired_device):
    # Unauthenticated checks
    assert client.post("/v1/executive/briefing/trigger").status_code == 401
    assert client.post("/v1/executive/gardening/trigger").status_code == 401

    headers = {"Authorization": f"Bearer {paired_device.token}"}

    # Trigger briefing
    res_b = client.post("/v1/executive/briefing/trigger", json={"hours": 48}, headers=headers)
    assert res_b.status_code == 200
    b_data = res_b.json()
    assert "briefing" in b_data
    assert "vitals" in b_data

    # Trigger gardening
    res_g = client.post("/v1/executive/gardening/trigger", json={"limit": 20}, headers=headers)
    assert res_g.status_code == 200
    g_data = res_g.json()
    assert g_data["status"] == "completed"
    assert "messages_processed" in g_data


def test_hardware_alerts_api(client):
    res = client.get("/v1/hardware/sensors/alerts")
    assert res.status_code == 200
    data = res.json()
    assert "alerts" in data
    assert "active_count" in data
    assert "smoothed_values" in data
    assert data["ok"] is True
