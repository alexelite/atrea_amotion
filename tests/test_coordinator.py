"""Tests for the Atrea coordinator."""

from __future__ import annotations

import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock

import pytest

import custom_components.atrea_amotion as atrea_module
from custom_components.atrea_amotion.__init__ import AtreaAMotionCoordinator


async def test_websocket_logs_never_include_authentication_payloads(hass, caplog):
    """Debug logs must be safe to share through both stages of login."""
    coordinator = AtreaAMotionCoordinator(
        hass, "Atrea", "192.0.2.10", "private-user", "private-password", "aMotion", "1"
    )
    coordinator.socket_state = "Open"
    coordinator.ws = Mock()
    coordinator._loop = asyncio.get_running_loop()
    with caplog.at_level(logging.DEBUG, logger="custom_components.atrea_amotion"):
        await coordinator.authenticate_with_server()
        sent = json.loads(coordinator.ws.send.call_args.args[0])
        assert sent["args"] == {"username": "private-user", "password": "private-password"}
        reply = json.dumps({"id": coordinator._login_msg_id, "code": "OK", "response": "private-token"})
        coordinator.on_message(coordinator.ws, reply[:20].encode())
        coordinator.on_message(coordinator.ws, reply[20:].encode())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        if coordinator._auth_task:
            await coordinator._auth_task
        assert coordinator._token == "private-token"
        sent = json.loads(coordinator.ws.send.call_args.args[0])
        assert sent["args"] == {"token": "private-token"}
        coordinator.on_message(coordinator.ws, 'private-prefix{"id": 999} "private-non-object"')
        await asyncio.sleep(0)
    for secret in ("private-user", "private-password", "private-token", "private-prefix", "private-non-object"):
        assert secret not in caplog.text
    assert "Publishing websocket message" in caplog.text
    assert "Received websocket message" in caplog.text
    await coordinator.async_shutdown()


async def test_reconnection_requires_fresh_live_and_filter_data(hass):
    """Cached values must not make a reconnected unit appear ready."""
    coordinator = AtreaAMotionCoordinator(hass, "Atrea", "192.0.2.10", "user", "pass", "aMotion", "1", expected_serial="SN-1")
    coordinator._loop = asyncio.get_running_loop()
    coordinator.socket_state = "Open"
    coordinator._authorized = True
    coordinator._apply_discovery({"production_number": "SN-1"})
    coordinator._apply_ui_info({})
    coordinator._apply_ui_diagram_data({})
    coordinator._apply_moments({})
    assert coordinator.available
    coordinator.on_close(None, 1000, "closed")
    await asyncio.sleep(0)
    coordinator.socket_state = "Open"
    coordinator._authorized = True
    assert not coordinator.available
    coordinator._apply_discovery({"production_number": "SN-1"})
    coordinator._apply_ui_info({})
    coordinator._apply_ui_diagram_data({})
    assert not coordinator.available
    coordinator._apply_moments({})
    assert coordinator.available
    await coordinator.async_shutdown()


def test_late_callbacks_ignore_closed_loop(hass):
    """Transport threads must not schedule work after loop shutdown."""
    coordinator = AtreaAMotionCoordinator(hass, "Atrea", "192.0.2.10", "user", "pass", "aMotion", "1")
    loop = asyncio.new_event_loop()
    loop.close()
    coordinator._loop = loop
    coordinator.on_close(None, 1000, "closed")
    coordinator.on_error(None, OSError("unreachable"))
    coordinator.on_message(None, '{"id": 1}')
    coordinator.on_open(Mock())


def test_wrong_serial_never_becomes_available(hass):
    coordinator = AtreaAMotionCoordinator(hass, "Atrea", "192.0.2.10", "user", "pass", "aMotion", "1", expected_serial="SN-1")
    coordinator.socket_state = "Open"
    coordinator._authorized = True
    coordinator._apply_discovery({"production_number": "SN-2"})
    coordinator._apply_ui_info({})
    coordinator._apply_ui_diagram_data({})
    coordinator._apply_moments({})
    assert not coordinator.available
    assert not coordinator._discovery_ready.is_set()


async def test_control_verifies_serial_before_sending_without_deadlock(hass):
    """Serial verification must work even while the request lock is held."""
    coordinator = AtreaAMotionCoordinator(hass, "Atrea", "192.0.2.10", "user", "pass", "aMotion", "1", expected_serial="SN-1")
    coordinator.socket_state = "Open"
    coordinator._authorized = True
    coordinator._ready.set()
    coordinator.open_wss_thread = AsyncMock(return_value=True)
    coordinator.authenticate_with_server = AsyncMock()
    endpoints = []

    def send(message):
        import json
        endpoint = json.loads(message)["endpoint"]
        endpoints.append(endpoint)
        if endpoint == "discovery":
            coordinator._apply_discovery({"production_number": "SN-1"})

    coordinator.ws = Mock(send=send, close=Mock())
    _, sent = await asyncio.wait_for(coordinator._async_send_request("control", {"variables": {"work_regime": "OFF"}}), timeout=2)
    assert sent
    assert endpoints == ["discovery", "control"]
    await coordinator.async_shutdown()


async def test_reconnect_cannot_send_queued_control_to_unverified_unit(hass):
    """A serial check before publish must not authorize a later connection."""
    coordinator = AtreaAMotionCoordinator(hass, "Atrea", "192.0.2.10", "user", "pass", "aMotion", "1", expected_serial="SN-1")
    coordinator._serial_verified = True
    coordinator.ws = Mock()

    async def reconnect():
        coordinator.socket_state = "Open"
        coordinator._serial_verified = False
        return False

    coordinator.connect_wss = reconnect
    assert not await coordinator.publish_wss({"endpoint": "control", "id": 1, "args": {}})
    coordinator.ws.send.assert_not_called()
    await coordinator.async_shutdown()


def test_ui_diagram_data_nested_payload_is_unwrapped(hass) -> None:
    """Nested ui_diagram_data payloads should be flattened for derived sensors."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator._apply_ui_diagram_data(
        {
            "ui_diagram_data": {
                "bypass_estim": 0,
                "damper_io_state": True,
                "fan_eta_operating_time": 12602,
                "fan_sup_operating_time": 12602,
            }
        }
    )

    assert coordinator.value("bypass_estim") == 0
    assert coordinator.value("damper_io_state") is True
    assert coordinator.value("fan_eta_operating_time") == 12602
    assert coordinator.value("fan_sup_operating_time") == 12602


def test_diagram_scheme_tooltips_become_diagram_fields(hass) -> None:
    """Variables listed by diagram components should be exposed as capabilities."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator._apply_diagram_scheme(
        {
            "components": {
                "externalExchangers": {
                    "preheater": {
                        "activity": "preheater_active",
                        "tooltips": ["preheater_type", "preheater_active", "preheater_factor"],
                        "type": "ELECTRO_PWM",
                    }
                }
            }
        }
    )

    assert coordinator.async_capabilities().diagram_fields == {
        "preheater_type",
        "preheater_active",
        "preheater_factor",
    }


@pytest.mark.parametrize(
    ("preheater", "data", "expected"),
    [
        ({"type": "ELECTRO_PWM"}, {"preheater_type": "OTHER"}, "ELECTRO_PWM"),
        ({}, {"preheater_type": "WATER_ON_OFF"}, "WATER_ON_OFF"),
        ({}, {}, None),
        (None, {}, None),
    ],
)
def test_preheater_type_prefers_diagram_scheme(hass, preheater, data, expected) -> None:
    """Preheater type should come from the scheme, then from live diagram data."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    coordinator._apply_diagram_scheme({"components": {"externalExchangers": {"preheater": preheater}}})
    coordinator._apply_ui_diagram_data(data)

    assert coordinator.value("preheater_type") == expected


def test_user_config_is_stored_and_available_for_entities(hass) -> None:
    """Persistent config values should be read from user_config_get."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator._apply_user_config(
        {
            "variables": {
                "season_request": "AUTO_TODA",
                "season_switch_temp": 18.5,
                "temp_oda_mean_interval": "HOURS_3",
            }
        }
    )

    assert coordinator.config_value("season_request") == "AUTO_TODA"
    assert coordinator.value("season_switch_temp") == 18.5
    assert coordinator.value("temp_oda_mean_interval") == "HOURS_3"


def test_motor_role_mapping_is_ambiguous_when_counters_match(hass) -> None:
    """Matching motor and fan counters should be reported as ambiguous."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator._apply_moments(
        {
            "m1_register": 45_395_468,
            "m2_register": 45_395_468,
        }
    )
    coordinator._apply_ui_diagram_data(
        {
            "ui_diagram_data": {
                "fan_eta_operating_time": 12609,
                "fan_sup_operating_time": 12609,
            }
        }
    )

    assert coordinator.value("motor_role_mapping") == "ambiguous"


def test_active_notifications_are_normalized_for_cards(hass) -> None:
    """Coordinator should flatten active states into localized card notifications."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator.capabilities.base_states = {
        105: {"id": 105, "purpose": "notify", "severity": 3, "type": "FILTER_INTERVAL"},
        999: {"id": 999, "purpose": "alarm_sr", "severity": 5, "type": "HEATER_FAULT_HEATER_1"},
    }

    coordinator._apply_ui_info(
        {
            "requests": {},
            "unit": {},
            "states": {
                "active": {
                    "105": {"active": True, "name": "FILTER_INTERVAL"},
                    "999": {"active": True, "name": "HEATER_FAULT_HEATER_1"},
                }
            },
        }
    )

    notifications = coordinator.value("notifications")

    assert notifications[0]["message_code"] == "E 999"
    assert notifications[0]["message"] == "Failure of heater A"
    assert notifications[1]["message_code"] == "S 105"
    assert notifications[1]["full_message"] == "S 105 - Filter replacement interval"
    assert coordinator.value("warning_count") == 1
    assert coordinator.value("fault_count") == 1
    assert coordinator.value("has_warning") is True
    assert coordinator.value("has_fault") is True


def test_ui_info_null_active_states_are_coerced_to_empty_dict(hass) -> None:
    """Null active states should not break derived-state refreshes."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator._apply_ui_info(
        {
            "requests": {},
            "unit": {},
            "states": {
                "active": None,
            },
        }
    )

    assert coordinator.state.active_states == {}
    assert coordinator.value("active_state_count") == 0
    assert coordinator.value("notifications") == []


async def test_optional_initial_state_uses_one_shared_timeout(hass, monkeypatch) -> None:
    """Modbus and update readiness should share one concurrent deadline."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    coordinator._modbus_ready.set()
    coordinator._update_ready.set()
    real_wait_for = asyncio.wait_for
    timeouts: list[float] = []

    async def tracked_wait_for(awaitable, timeout):
        timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(atrea_module.asyncio, "wait_for", tracked_wait_for)

    await coordinator._async_wait_for_optional_initial_state()

    assert timeouts == [atrea_module.OPTIONAL_INITIAL_STATE_TIMEOUT]


async def test_optional_initial_state_tolerates_partial_response(hass, monkeypatch) -> None:
    """A missing optional endpoint should not prevent setup from continuing."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    coordinator._apply_update({"autoupdate": True})
    monkeypatch.setattr(atrea_module, "OPTIONAL_INITIAL_STATE_TIMEOUT", 0.01)

    await coordinator._async_wait_for_optional_initial_state()

    assert coordinator._update_ready.is_set()
    assert not coordinator._modbus_ready.is_set()
    assert coordinator.value("autoupdate_enabled") is True


def test_websocket_parser_reassembles_split_json(hass) -> None:
    """JSON split across callbacks should be handled once it is complete."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    messages: list[dict] = []
    coordinator._handle_message_on_loop = messages.append  # type: ignore[method-assign]

    coordinator._handle_message_text_on_loop('{"id": 1, "response":')
    assert messages == []

    coordinator._handle_message_text_on_loop('{"ok": true}}')

    assert messages == [{"id": 1, "response": {"ok": True}}]
    assert coordinator._message_buffer == ""


def test_websocket_parser_handles_concatenated_json(hass) -> None:
    """Multiple JSON objects in one callback should be handled in order."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    messages: list[dict] = []
    coordinator._handle_message_on_loop = messages.append  # type: ignore[method-assign]

    coordinator._handle_message_text_on_loop('{"id": 1}{"id": 2}\n')

    assert messages == [{"id": 1}, {"id": 2}]
    assert coordinator._message_buffer == ""


async def test_websocket_close_discards_partial_json(hass) -> None:
    """A partial payload from a closed socket must not reach a new session."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )
    coordinator._loop = asyncio.get_running_loop()
    coordinator._ready.set()
    coordinator._handle_message_text_on_loop('{"id": 1')

    coordinator.on_close(None, 1000, "test close")
    await asyncio.sleep(0)

    assert coordinator._message_buffer == ""
    assert not coordinator._ready.is_set()
    await coordinator.async_shutdown()


async def test_async_control_reauthenticates_after_unauthorized(hass) -> None:
    """Control writes should retry once after websocket authorization expires."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    sent_requests: list[tuple[str, object]] = []
    reauth_calls = 0
    control_attempts = 0

    async def fake_async_request(endpoint: str, args: object = None) -> bool:
        sent_requests.append((endpoint, args))
        return True

    async def fake_async_request_message(endpoint: str, args: object = None, timeout: float = 10):
        nonlocal control_attempts
        assert endpoint == "control"
        control_attempts += 1
        if control_attempts == 1:
            return {"id": 1, "code": "UNAUTHORIZED", "response": None, "type": "response"}
        return {"id": 2, "code": "OK", "response": "OK", "type": "response"}

    async def fake_reauthorize() -> bool:
        nonlocal reauth_calls
        reauth_calls += 1
        return True

    coordinator.async_request = fake_async_request  # type: ignore[method-assign]
    coordinator._async_request_message = fake_async_request_message  # type: ignore[method-assign]
    coordinator._async_reauthorize_session = fake_reauthorize  # type: ignore[method-assign]

    assert await coordinator.async_control({"work_regime": "OFF"}) is True
    assert control_attempts == 2
    assert reauth_calls == 1
    assert coordinator.requested_value("work_regime") == "OFF"
    assert ("control_panel", None) in sent_requests
    assert ("ui_info", None) in sent_requests
    await coordinator.async_shutdown()


async def test_async_request_message_times_out_when_response_never_arrives(hass) -> None:
    """Tracked request waiters should be cleaned up after timeouts."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    async def fake_publish_wss(payload):
        return True

    coordinator.publish_wss = fake_publish_wss  # type: ignore[method-assign]

    response = await coordinator._async_request_message("control", {"variables": {}}, timeout=0.01)

    assert response is None
    assert coordinator._response_waiters == {}
    assert coordinator._pending_requests == {}


async def test_async_set_config_refreshes_readback_and_confirms_applied(hass) -> None:
    """Config writes should be confirmed via user_config_get."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    config_reads = 0

    async def fake_async_request(endpoint: str, args: object = None) -> bool:
        nonlocal config_reads
        if endpoint == "user_config_get":
            config_reads += 1
            coordinator._apply_user_config({"variables": {"temp_oda_mean_interval": "HOURS_1"}})
        return True

    async def fake_async_request_message(endpoint: str, args: object = None, timeout: float = 10):
        assert endpoint == "config"
        return {"id": 1, "code": "OK", "response": "OK", "type": "response"}

    coordinator.async_request = fake_async_request  # type: ignore[method-assign]
    coordinator._async_request_message = fake_async_request_message  # type: ignore[method-assign]

    assert await coordinator.async_set_config("temp_oda_mean_interval", "HOURS_1") is True
    assert config_reads == 1


def test_config_variables_for_write_groups_auto_season_settings(hass) -> None:
    """Season-related config writes should include coupled values in auto modes."""
    coordinator = AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )

    coordinator.state.config = {
        "season_request": "AUTO_TODA",
        "season_switch_temp": 18.0,
        "temp_oda_mean_interval": "HOURS_3",
    }

    assert coordinator._config_variables_for_write("temp_oda_mean_interval", "HOURS_1") == {
        "season_request": "AUTO_TODA",
        "season_switch_temp": 18.0,
        "temp_oda_mean_interval": "HOURS_1",
    }
    assert coordinator._config_variables_for_write("season_request", "HEATING") == {
        "season_request": "HEATING"
    }
