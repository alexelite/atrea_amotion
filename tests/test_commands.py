"""A command the unit refuses must not look successful."""

from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.atrea_amotion import AtreaAMotionCoordinator

COMMANDS = [
    ("async_control", ({"temp_request": 20.0},), "control"),
    ("async_set_config", ("season_switch_temp", 16.0), "config"),
    ("async_set_unit_name", ("Unit",), "unit/set"),
    ("async_set_modbus_enabled", (True,), "modbus/set"),
    ("async_set_autoupdate_enabled", (False,), "update/set"),
    ("async_reset_filter_interval", (), "control_admin/config/moments/reset/filter"),
    ("async_reboot", (), "reboot"),
]


def _coordinator(hass, *replies):
    coordinator = AtreaAMotionCoordinator(
        hass, "Unit", "192.0.2.10", "user", "pass", "aMotion", "1"
    )
    coordinator._async_request_message = AsyncMock(side_effect=replies)
    coordinator.async_request = AsyncMock(return_value=True)
    return coordinator


@pytest.mark.parametrize(("method", "args", "endpoint"), COMMANDS)
@pytest.mark.parametrize(("granted", "label"), [("admin", "Administrator"), ("control", "Control")])
async def test_missing_permission_is_reported(hass, method, args, endpoint, granted, label):
    """The error names the permission reported by the unit, not the user."""
    coordinator = _coordinator(hass, {
        "code": "FORBIDDEN", "response": None,
        "error": f'Forbidden: Missing permission "{granted}" for user "private" on device unit',
    })
    with pytest.raises(HomeAssistantError) as raised:
        await getattr(coordinator, method)(*args)
    assert raised.value.translation_key == "command_forbidden"
    assert raised.value.translation_placeholders == {"permission": label}
    assert "private" not in str(raised.value)
    assert coordinator._async_request_message.await_args.args[0] == endpoint
    coordinator.async_request.assert_not_awaited()
    assert coordinator.state.requests == {}
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("method", "args", "endpoint"), COMMANDS)
async def test_other_refusal_is_reported(hass, method, args, endpoint):
    """Refusals without a permission still surface their code."""
    coordinator = _coordinator(hass, {"code": "BAD_REQUEST", "error": None})
    with pytest.raises(HomeAssistantError, match="BAD_REQUEST"):
        await getattr(coordinator, method)(*args)
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("method", "args", "endpoint"), COMMANDS)
async def test_missing_reply(hass, method, args, endpoint):
    """Only commands without another confirmation treat silence as an error."""
    coordinator = _coordinator(hass, None)
    if endpoint in {"control", "config", "reboot"}:
        await getattr(coordinator, method)(*args)
    else:
        with pytest.raises(HomeAssistantError) as raised:
            await getattr(coordinator, method)(*args)
        assert raised.value.translation_key == "command_no_reply"
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("method", "args", "endpoint"), COMMANDS[2:])
async def test_expired_session_is_renewed(hass, method, args, endpoint):
    """Every command is retried once after reauthorization."""
    coordinator = _coordinator(hass, {"code": "UNAUTHORIZED"}, {"code": "OK", "response": "OK"})
    coordinator._async_reauthorize_session = AsyncMock(return_value=True)
    assert await getattr(coordinator, method)(*args) is True
    assert coordinator._async_request_message.await_count == 2
    await coordinator.async_shutdown()
