"""Tests for Robot Embodiment Tools, ToolRegistry Integration, and REST API Endpoints."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.modules.hardware.unified_bridge import (
    UnifiedRobotBridge,
    get_unified_bridge,
    set_unified_bridge,
)
from app.main import app
from app.modules.hardware.tools_arduino import arduino_led, arduino_pattern, arduino_read
from app.tools.registry import ToolRegistry
from app.modules.hardware.tools_robot import (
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
        self.usb_bridge = type("MockUsb", (), {"is_connected": connected, "port": "/dev/ttyACM1"})()
        self.ble_bridge = type("MockBle", (), {"is_connected": False})()
        self.last_telemetry_at: float | None = 1760000000.0 if connected else None
        self.last_command_at: float | None = 1760000001.0 if connected else None
        self.last_error: str | None = None
        self.protocol_version: int | None = 1 if connected else None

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

    async def set_led(
        self,
        r: int,
        g: int,
        b: int,
        pattern: str = "solid",
        *,
        timeout: float | None = None,
    ) -> dict:
        self.dispatched_actions.append(
            ("led", {"r": r, "g": g, "b": b, "pattern": pattern})
        )
        if not self._connected:
            return {"ok": False, "error": "Robot hardware not connected"}
        return {"ok": True, "action": "led", "transport": self.active_transport}


@pytest.mark.asyncio
async def test_arduino_led_uses_unified_bridge():
    """The agent LED tool dispatches through the unified bridge (BLE-only included)."""
    mock = MockUnifiedBridge(connected=True)
    mock.usb_bridge.is_connected = False
    mock.ble_bridge.is_connected = True
    mock._connected = True
    set_unified_bridge(mock)  # type: ignore[arg-type]

    res = await arduino_led(0, 255, 0)

    assert res["ok"] is True
    assert mock.dispatched_actions[-1] == (
        "led",
        {"r": 0, "g": 255, "b": 0, "pattern": "solid"},
    )


@pytest.mark.asyncio
async def test_arduino_tools_read_from_unified_bridge():
    """arduino_read and arduino_pattern use the unified bridge by default."""
    mock = MockUnifiedBridge(connected=True)
    set_unified_bridge(mock)  # type: ignore[arg-type]

    readings = arduino_read()
    assert readings["ok"] is True

    pattern = await arduino_pattern("alert")
    assert pattern["ok"] is True
    assert pattern["preset"] == "alert"
    assert mock.dispatched_actions[-1][0] == "led"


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


@pytest.mark.asyncio
async def test_status_reports_handshake_and_last_seen_fields():
    """Status distinguishes an open port from a responding firmware."""
    mock = MockUnifiedBridge(connected=True)
    set_unified_bridge(mock)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/v1/hardware/status")).json()

    assert body["transport"] == "usb"
    assert body["usb_connected"] is True
    assert body["ble_connected"] is False
    assert body["port"] == "/dev/ttyACM1"
    assert body["last_telemetry_at"] == 1760000000.0
    assert body["last_command_at"] == 1760000001.0
    assert "last_error" in body
    assert body["protocol_version"] == 1


@pytest.mark.asyncio
async def test_status_reports_protocol_error_for_telemetry_only_firmware():
    """Telemetry-only firmware shows port open but a handshake error, not 'ok'."""
    mock = MockUnifiedBridge(connected=True)
    mock.last_command_at = None
    mock.protocol_version = None
    mock.last_error = "Handshake failed: command timed out after 1.0s"
    set_unified_bridge(mock)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/v1/hardware/status")).json()

    assert body["connected"] is True
    assert body["protocol_version"] is None
    assert "handshake failed" in body["last_error"].lower()


class PressureMockUnifiedBridge(MockUnifiedBridge):
    """Mock bridge that reports pressure in the firmware's kPa-era fields."""

    def __init__(self, telemetry: dict) -> None:
        super().__init__(connected=True)
        self._telemetry = telemetry

    @property
    def latest_telemetry(self) -> dict:
        return dict(self._telemetry)


@pytest.mark.asyncio
async def test_status_normalizes_kpa_pressure_to_hpa():
    """Status telemetry uses the same <200 -> x10 rule as arduino_read/telemetry."""
    mock = PressureMockUnifiedBridge(
        {"press": 91.7, "pressHpa": 91.7, "temp": 28.4, "transport": "usb"}
    )
    set_unified_bridge(mock)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/v1/hardware/status")).json()

    assert body["telemetry"]["press"] == 917.0
    assert body["telemetry"]["pressHpa"] == 917.0
    assert body["telemetry"]["temp"] == 28.4


@pytest.mark.asyncio
async def test_status_does_not_double_normalize_hpa_pressure():
    """A 917.0 hPa frame stays 917.0; the heuristic is not applied twice."""
    mock = PressureMockUnifiedBridge(
        {"press": 917.0, "pressHpa": 917.0, "pressure": 1013.2, "transport": "usb"}
    )
    set_unified_bridge(mock)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/v1/hardware/status")).json()

    assert body["telemetry"]["press"] == 917.0
    assert body["telemetry"]["pressHpa"] == 917.0
    assert body["telemetry"]["pressure"] == 1013.2


class RejectingFirmwareBridge(MockUnifiedBridge):
    """Mock compat firmware: only ping/led exist, every motion/chime is unknown."""

    async def nod(self, count: int = 1, angle: int = 25, duration_ms: int = 400) -> dict:
        return self._reject("nod")

    async def wave(self, count: int = 3, duration_ms: int = 800) -> dict:
        return self._reject("wave")

    async def look_at(self, pan: float, tilt: float, duration_ms: int = 500) -> dict:
        return self._reject("look_at")

    async def express(self, state: str, duration_ms: int | None = None) -> dict:
        return self._reject("express")

    async def play_chime(self, melody: str = "ping") -> dict:
        return self._reject("chime")

    def _reject(self, command: str) -> dict:
        self.dispatched_actions.append((command, {}))
        return {
            "id": f"cmd_{command}",
            "v": 1,
            "ok": False,
            "error": f"Unknown command: {command}",
            "transport": self.active_transport,
        }


@pytest.mark.asyncio
async def test_robot_express_reports_firmware_rejection():
    """The compat firmware has no express command; the tool must say so."""
    bridge = RejectingFirmwareBridge(connected=True)

    result = await robot_express("curious", bridge=bridge)  # type: ignore[arg-type]

    assert result["ok"] is False
    assert "Unknown command: express" in result["error"]
    assert result["firmware_supported_commands"] == ["ping", "led"]
    assert "not available" in result["firmware_limitation"]
    assert bridge.dispatched_actions == [("express", {})]


@pytest.mark.asyncio
async def test_robot_chime_reports_firmware_rejection():
    """The compat firmware has no chime command; the tool must say so."""
    bridge = RejectingFirmwareBridge(connected=True)

    result = await robot_chime("happy", bridge=bridge)  # type: ignore[arg-type]

    assert result["ok"] is False
    assert "Unknown command: chime" in result["error"]
    assert result["firmware_supported_commands"] == ["ping", "led"]


@pytest.mark.asyncio
async def test_motion_actions_do_not_claim_success_on_rejection():
    """nod/wave/look_at are also outside the ping+led protocol subset."""
    bridge = RejectingFirmwareBridge(connected=True)
    tools = RobotTools(bridge=bridge)  # type: ignore[arg-type]

    results = [
        await tools.robot_nod(),
        await tools.robot_wave(),
        await tools.robot_look_at(),
    ]

    for result in results:
        assert result["ok"] is False
        assert result["error"].startswith("Unknown command:")
        assert result["firmware_supported_commands"] == ["ping", "led"]


@pytest.mark.asyncio
async def test_robot_api_reports_firmware_rejection_for_express():
    """The REST endpoint must not turn a firmware rejection into success."""
    bridge = RejectingFirmwareBridge(connected=True)
    set_unified_bridge(bridge)  # type: ignore[arg-type]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/v1/hardware/express", json={"state": "curious"})

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "Unknown command: express" in body["error"]


@pytest.mark.asyncio
async def test_supported_robot_action_stays_successful():
    """A mock firmware that supports an action still reports ok:true unchanged."""
    bridge = MockUnifiedBridge(connected=True)

    result = await robot_express("curious", bridge=bridge)  # type: ignore[arg-type]

    assert result["ok"] is True
    assert "firmware_limitation" not in result


@pytest.mark.asyncio
async def test_telemetry_includes_last_seen_and_protocol_fields():
    """Telemetry response carries last_telemetry_at, last_error, and protocol_version."""
    import uuid

    from app.auth.pairing import PairingService
    from app.db.repositories.users import UserRepo

    mock = MockUnifiedBridge(connected=True)
    set_unified_bridge(mock)  # type: ignore[arg-type]

    user_id = f"telemetry-{uuid.uuid4().hex}"
    UserRepo(app.state.db).create(user_id, user_id=user_id)
    pairing = PairingService(app.state.db)
    token = pairing.exchange(pairing.create_code(user_id), "telemetry-test").token
    headers = {"Authorization": f"Bearer {token}"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = (await client.get("/v1/hardware/telemetry", headers=headers)).json()

    assert body["last_telemetry_at"] == 1760000000.0
    assert body["protocol_version"] == 1
    assert "last_error" in body
