"""Tests for Robot Embodiment Tools, ToolRegistry Integration, and REST API Endpoints."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.hardware.unified_bridge import (
    UnifiedRobotBridge,
    get_unified_bridge,
    set_unified_bridge,
)
from app.main import app
from app.tools.registry import ToolRegistry
from app.tools.robot import (
    RobotTools,
    robot_chime,
    robot_express,
    robot_look_at,
    robot_nod,
    robot_wave,
)


class MockUnifiedBridge:
    """Mock UnifiedRobotBridge for tool and API testing."""

    def __init__(self, connected: bool = True) -> None:
        self._connected = connected
        self.dispatched_actions: list[tuple[str, dict]] = []

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def active_transport(self) -> str:
        return "usb" if self._connected else "none"

    @property
    def latest_telemetry(self) -> dict:
        return {
            "s_pan": 90,
            "s_tilt": 90,
            "s_wave": 30,
            "robot_state": "idle",
            "transport": self.active_transport,
        }

    async def nod(self, count: int = 1, angle: int = 25, duration_ms: int = 400) -> dict:
        self.dispatched_actions.append(("nod", {"count": count, "angle": angle, "duration_ms": duration_ms}))
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "nod", "transport": "usb"}

    async def wave(self, count: int = 3, duration_ms: int = 800) -> dict:
        self.dispatched_actions.append(("wave", {"count": count, "duration_ms": duration_ms}))
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "wave", "transport": "usb"}

    async def look_at(self, pan: float | int, tilt: float | int, duration_ms: int = 500) -> dict:
        self.dispatched_actions.append(("look_at", {"pan": pan, "tilt": tilt, "duration_ms": duration_ms}))
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "look_at", "pan": pan, "tilt": tilt, "transport": "usb"}

    async def express(self, state: str, duration_ms: int | None = None) -> dict:
        self.dispatched_actions.append(("express", {"state": state, "duration_ms": duration_ms}))
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "express", "state": state, "transport": "usb"}

    async def play_chime(self, melody: str = "ping") -> dict:
        self.dispatched_actions.append(("chime", {"melody": melody}))
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "chime", "melody": melody, "transport": "usb"}


@pytest.mark.asyncio
async def test_robot_tools_when_disconnected():
    """Tools must return graceful error when robot is offline."""
    offline_bridge = MockUnifiedBridge(connected=False)
    set_unified_bridge(offline_bridge)  # type: ignore[arg-type]

    res_nod = await robot_nod(bridge=offline_bridge)  # type: ignore[arg-type]
    assert res_nod["ok"] is False
    assert "not connected" in res_nod["error"].lower()

    res_wave = await robot_wave(bridge=offline_bridge)  # type: ignore[arg-type]
    assert res_wave["ok"] is False

    res_look = await robot_look_at(pan=90, tilt=90, bridge=offline_bridge)  # type: ignore[arg-type]
    assert res_look["ok"] is False

    res_exp = await robot_express(state="alert", bridge=offline_bridge)  # type: ignore[arg-type]
    assert res_exp["ok"] is False

    res_chime = await robot_chime(melody="startup", bridge=offline_bridge)  # type: ignore[arg-type]
    assert res_chime["ok"] is False


@pytest.mark.asyncio
async def test_robot_tools_when_connected():
    """Verify tool parameter dispatch when robot is connected."""
    mock = MockUnifiedBridge(connected=True)
    tools = RobotTools(bridge=mock)  # type: ignore[arg-type]

    # 1. Nod
    nod_res = await tools.robot_nod(count=2, angle=35, duration_ms=450)
    assert nod_res["ok"] is True
    assert mock.dispatched_actions[-1] == ("nod", {"count": 2, "angle": 35, "duration_ms": 450})

    # 2. Wave
    wave_res = await tools.robot_wave(count=5, duration_ms=1000)
    assert wave_res["ok"] is True
    assert mock.dispatched_actions[-1] == ("wave", {"count": 5, "duration_ms": 1000})

    # 3. Look At
    look_res = await tools.robot_look_at(pan=120.0, tilt=70.0, duration_ms=650)
    assert look_res["ok"] is True
    assert mock.dispatched_actions[-1] == ("look_at", {"pan": 120.0, "tilt": 70.0, "duration_ms": 650})

    # 4. Express
    exp_res = await tools.robot_express(state="curious")
    assert exp_res["ok"] is True
    assert mock.dispatched_actions[-1] == ("express", {"state": "curious", "duration_ms": None})

    # 5. Chime
    chime_res = await tools.robot_chime(melody="happy")
    assert chime_res["ok"] is True
    assert mock.dispatched_actions[-1] == ("chime", {"melody": "happy"})


def test_robot_tools_registration_in_tool_registry():
    """Verify RobotTools are registered with correct schemas in ToolRegistry."""
    mock = MockUnifiedBridge(connected=True)
    tools = RobotTools(bridge=mock)  # type: ignore[arg-type]
    tool_map = tools.as_tool_map()

    assert set(tool_map.keys()) == {
        "robot_nod",
        "robot_wave",
        "robot_look_at",
        "robot_express",
        "robot_chime",
    }

    registry = ToolRegistry.from_tool_map(tool_map)
    for name in ("robot_nod", "robot_wave", "robot_look_at", "robot_express", "robot_chime"):
        defn = registry.get(name)
        assert defn is not None
        assert defn.name == name
        assert callable(defn.handler)


@pytest.mark.asyncio
async def test_robot_rest_api_endpoints():
    """Test REST API routes for nod, wave, look_at, express, chime, and status."""
    mock = MockUnifiedBridge(connected=True)
    # Assign the mock to both the unified bridge and default bridge
    set_unified_bridge(mock)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Nod
        res_nod = await client.post("/v1/hardware/nod", json={"count": 1, "angle": 25, "duration_ms": 400})
        assert res_nod.status_code == 200
        assert res_nod.json()["ok"] is True
        assert res_nod.json()["action"] == "nod"

        # 2. Wave
        res_wave = await client.post("/v1/hardware/wave", json={"count": 3, "duration_ms": 800})
        assert res_wave.status_code == 200
        assert res_wave.json()["ok"] is True
        assert res_wave.json()["action"] == "wave"

        # 3. Look At
        res_look = await client.post("/v1/hardware/look_at", json={"pan": 110.0, "tilt": 85.0, "duration_ms": 500})
        assert res_look.status_code == 200
        assert res_look.json()["ok"] is True
        assert res_look.json()["action"] == "look_at"

        # 4. Express
        res_exp = await client.post("/v1/hardware/express", json={"state": "curious"})
        assert res_exp.status_code == 200
        assert res_exp.json()["ok"] is True
        assert res_exp.json()["action"] == "express"

        # 5. Chime
        res_chime = await client.post("/v1/hardware/chime", json={"melody": "happy"})
        assert res_chime.status_code == 200
        assert res_chime.json()["ok"] is True
        assert res_chime.json()["action"] == "chime"

        # 6. Status
        res_st = await client.get("/v1/hardware/status")
        assert res_st.status_code == 200
        assert res_st.json()["ok"] is True
        assert res_st.json()["connected"] is True
        assert res_st.json()["active_transport"] == "usb"
        assert res_st.json()["telemetry"]["s_pan"] == 90
