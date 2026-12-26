"""Tests for Multimodal Vision agent tools (camera_snapshot and screen_capture)."""

from __future__ import annotations

import json
import pytest

from app.db.repositories.approvals import ApprovalRepo
from app.modules.hardware.arduino import ArduinoBridge
from app.modules.hardware.tools_arduino import set_default_bridge
from app.tools.registry import ApprovalRequiredError, ToolRegistry
from app.modules.hardware.tools_vision import (
    VisionTools,
    camera_snapshot,
    screen_capture,
    update_latest_frame,
)


@pytest.fixture(autouse=True)
def clean_bridge():
    """Ensure clean bridge state around every test."""
    set_default_bridge(None)
    yield
    set_default_bridge(None)


@pytest.mark.asyncio
async def test_camera_snapshot_basic():
    """camera_snapshot returns success with general focus hint."""
    res = await camera_snapshot(focus_hint="macro", include_sensors=False)
    assert res["ok"] is True
    assert res["action"] == "camera_snapshot"
    assert res["focus_hint"] == "macro"
    assert res["sensors"] is None
    assert getattr(camera_snapshot, "requires_approval", False) is False


@pytest.mark.asyncio
async def test_camera_snapshot_with_sensors():
    """camera_snapshot captures latest Arduino sensor telemetry."""
    bridge = ArduinoBridge(port="/dev/null")
    bridge.connected = True
    bridge.handle_line(json.dumps({
        "evt": "telemetry",
        "temp": 25.1,
        "hum": 52.0,
        "light": 410,
    }))
    set_default_bridge(bridge)

    res = await camera_snapshot(focus_hint="device", include_sensors=True, bridge=bridge)
    assert res["ok"] is True
    assert res["sensors"] is not None
    assert res["sensors"]["temp"] == 25.1
    assert res["sensors"]["light"] == 410


@pytest.mark.asyncio
async def test_camera_snapshot_with_frame_buffer():
    """camera_snapshot captures latest frame from buffer if available."""
    sample_frame = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRtest"
    update_latest_frame(sample_frame, mime_type="image/png")

    res = await camera_snapshot(focus_hint="text", include_sensors=False)
    assert res["ok"] is True
    assert res["has_image"] is True
    assert res["image_mime_type"] == "image/png"
    assert res["image_base64"] is not None


@pytest.mark.asyncio
async def test_screen_capture_requires_approval_flag():
    """screen_capture has requires_approval flag set to True for security gating."""
    assert getattr(screen_capture, "requires_approval", False) is True

    res = await screen_capture(target="active_window")
    assert res["ok"] is True
    assert res["action"] == "screen_capture"
    assert res["target"] == "active_window"


def test_vision_tools_registration(db):
    """VisionTools registered in ToolRegistry properly sets approval requirements."""
    repo = ApprovalRepo(db)
    registry = ToolRegistry(approval_repo=repo)

    vision_tools = VisionTools()
    for name, fn in vision_tools.as_tool_map().items():
        registry.register(fn, name=name)

    assert "camera_snapshot" in registry
    assert "screen_capture" in registry

    cam_tool = registry.get("camera_snapshot")
    assert cam_tool is not None
    assert cam_tool.needs_approval is False

    screen_tool = registry.get("screen_capture")
    assert screen_tool is not None
    assert screen_tool.needs_approval is True


@pytest.mark.asyncio
async def test_screen_capture_approval_flow(db):
    """Calling screen_capture through ToolRegistry without prior approval raises ApprovalRequiredError."""
    repo = ApprovalRepo(db)
    registry = ToolRegistry(approval_repo=repo)

    vision_tools = VisionTools()
    for name, fn in vision_tools.as_tool_map().items():
        registry.register(fn, name=name)

    args = {"target": "desktop"}
    # Calling screen_capture requires approval
    with pytest.raises(ApprovalRequiredError) as exc_info:
        await registry.execute_async("screen_capture", args, user_id="u_local")

    approval_id = exc_info.value.approval_id
    assert exc_info.value.tool_name == "screen_capture"

    # Verify pending approval is stored in repo
    pending = repo.get(approval_id)
    assert pending is not None
    assert pending["tool_name"] == "screen_capture"
    assert pending["status"] == "pending"

    # Approve request
    resolved = repo.resolve(approval_id, decision="approved", resolved_by="u_local")
    assert resolved is not None
    assert resolved["status"] == "approved"

    # Now executing should succeed with approved hash
    res = await registry.execute_async("screen_capture", args, user_id="u_local")
    assert res["ok"] is True
    assert res["action"] == "screen_capture"
    assert res["target"] == "desktop"
