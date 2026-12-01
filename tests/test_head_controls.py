"""Camera head controls use the live pose and leave the body yaw alone."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.reachy_mini import button as button_platform
from custom_components.reachy_mini.const import (
    DOMAIN,
    ENDPOINT_HEAD_STATE,
    ENDPOINT_MOVE_GOTO,
    ENDPOINT_MOVE_RUNNING,
)

from .conftest import BASE_URL


@pytest.mark.parametrize(
    ("direction", "expected_angles"),
    [
        ("left", (2, 5, 65)),
        ("right", (2, 5, 45)),
        ("up", (2, -5, 55)),
        ("down", (2, 15, 55)),
        ("center", (0, 0, 45)),
    ],
)
async def test_dashboard_button_aims_from_live_pose(
    hass, coordinator, config_entry, aioclient_mock, direction, expected_angles
) -> None:
    """Every camera action is registered and sends a head-only movement."""
    hass.data[DOMAIN] = {config_entry.entry_id: coordinator}
    coordinator.async_set_updated_data(
        {"daemon_state": "running", "motor_mode": "enabled"}
    )
    add_entities = Mock()
    await button_platform.async_setup_entry(hass, config_entry, add_entities)
    buttons = {
        entity.entity_description.key: entity
        for entity in add_entities.call_args.args[0]
    }
    button = buttons[f"look_{direction}"]
    assert button.available

    translation = {"x": 0.001, "y": -0.003, "z": 0.007}
    pose = dict(zip(("roll", "pitch", "yaw"), map(math.radians, (2, 5, 55))))
    heading = math.radians(45)
    aioclient_mock.get(
        BASE_URL + ENDPOINT_HEAD_STATE,
        json={
            "control_mode": "enabled",
            "head_pose": translation | pose,
            "body_yaw": heading,
        },
    )
    aioclient_mock.get(BASE_URL + ENDPOINT_MOVE_RUNNING, json=[])
    aioclient_mock.post(BASE_URL + ENDPOINT_MOVE_GOTO, json={"uuid": "move"})

    await button.async_press()

    [(_, url, body, _)] = [
        call for call in aioclient_mock.mock_calls if call[0] == "POST"
    ]
    assert url.path == ENDPOINT_MOVE_GOTO
    expected_pose = translation | dict(
        zip(("roll", "pitch", "yaw"), map(math.radians, expected_angles))
    )
    assert body["head_pose"] == pytest.approx(expected_pose)
    assert body["body_yaw"] == heading
    assert body["duration"] > 0
    assert "antennas" not in body


@pytest.mark.parametrize(
    ("direction", "head_yaw", "body_yaw", "expected"),
    [
        ("left", 32, 0, 35),
        ("left", 42, 0, None),
        ("right", 42, 0, 32),
        ("left", -179, 160, None),
        ("right", -179, 160, 171),
    ],
)
async def test_pan_limits(
    coordinator, monkeypatch, direction, head_yaw, body_yaw, expected
):
    """Limit steps without snapping a head that is already further out."""
    state = {
        "control_mode": "enabled",
        "head_pose": {
            "x": 0.0,
            "y": 0.0,
            "z": 0.0,
            "pitch": 0.0,
            "roll": 0.0,
            "yaw": math.radians(head_yaw),
        },
        "body_yaw": math.radians(body_yaw),
    }
    monkeypatch.setattr(coordinator, "_fetch_json", AsyncMock(side_effect=[state, []]))
    post = AsyncMock()
    monkeypatch.setattr(coordinator, "async_post", post)

    await coordinator.async_look(direction)

    if expected is None:
        post.assert_not_awaited()
    else:
        assert math.degrees(
            post.call_args.kwargs["body"]["head_pose"]["yaw"]
        ) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("mode", "running", "message"),
    [
        ("disabled", [], "Enable the Reachy Mini motors"),
        ("gravity_compensation", [], "Enable the Reachy Mini motors"),
        ("enabled", [{"uuid": "other"}], "already running a move"),
        ("enabled", [], "Could not read the Reachy Mini head pose"),
    ],
)
async def test_head_controls_reject_unusable_motion_state(
    coordinator, aioclient_mock, mode, running, message
) -> None:
    """A disabled, moving, or invalid robot receives no movement command."""
    aioclient_mock.get(BASE_URL + ENDPOINT_HEAD_STATE, json={"control_mode": mode})
    aioclient_mock.get(BASE_URL + ENDPOINT_MOVE_RUNNING, json=running)

    with pytest.raises(HomeAssistantError, match=message):
        await coordinator.async_look("left")

    assert all(call[0] == "GET" for call in aioclient_mock.mock_calls)
