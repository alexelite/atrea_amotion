"""Tests for inputs configured and named by the user in the unit."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_HOST, CONF_NAME, PERCENTAGE

from custom_components.atrea_amotion import (
    TRIGGER_VALUES_ENDPOINT,
    AtreaAMotionCoordinator,
)
from custom_components.atrea_amotion.const import DOMAIN
from custom_components.atrea_amotion.sensor import (
    AtreaTriggerValueSensor,
    _trigger_value_name,
    _trigger_value_type,
    async_setup_entry,
)

HUMIDITY = {
    "triggerId": 3,
    "internalId": None,
    "name": "vlhkost prizemi",
    "step": 0.1,
    "unit": "%rH",
    "value": 48.4321,
}


def _coordinator(hass) -> AtreaAMotionCoordinator:
    return AtreaAMotionCoordinator(
        hass=hass,
        name="Atrea",
        host="192.0.2.10",
        username="user",
        password="pass",
        model="aMotion",
        version="1.0.0",
    )


def _answer(coordinator, message_id=5, **message) -> None:
    coordinator._pending_requests[message_id] = TRIGGER_VALUES_ENDPOINT
    coordinator._handle_message_on_loop({"id": message_id, "type": "response", **message})


def _list(*items):
    return {"code": "OK", "response": {"get_triggered_variable_list": list(items)}}


async def _sensors(hass, coordinator, MockConfigEntry):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_NAME: "Atrea", CONF_HOST: "192.0.2.10"})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"atrea": coordinator}
    added = []
    await async_setup_entry(hass, entry, added.extend)
    return entry, lambda: [e for e in added if isinstance(e, AtreaTriggerValueSensor)]


async def test_named_humidity_becomes_a_sensor_and_follows_changes(hass, MockConfigEntry) -> None:
    """The list creates the sensor, a pushed change only carries the value."""
    coordinator = _coordinator(hass)
    _answer(coordinator, **_list(HUMIDITY, {**HUMIDITY, "internalId": 2, "name": "vlhkost podkrovi", "value": 49.3}))
    _, sensors = await _sensors(hass, coordinator, MockConfigEntry)

    first, second = sensors()
    assert (first.name, second.name) == ("vlhkost prizemi", "vlhkost podkrovi")
    assert first.unique_id.endswith("-trigger_value_3")
    assert second.unique_id.endswith("-trigger_value_3_2")
    assert first.device_class is SensorDeviceClass.HUMIDITY
    assert first.native_unit_of_measurement == PERCENTAGE
    assert first.native_value == 48.4

    coordinator._handle_message_on_loop(
        {"event": "triggered_variable_change", "args": [{"triggerId": 3, "value": 51.0}]}
    )
    assert (first.native_value, second.native_value) == (51.0, 49.3)
    assert first.name == "vlhkost prizemi"
    await coordinator.async_shutdown()


async def test_input_that_appears_later_is_added_once(hass, MockConfigEntry) -> None:
    """A slow answer or an input configured later needs no reload."""
    coordinator = _coordinator(hass)
    entry, sensors = await _sensors(hass, coordinator, MockConfigEntry)
    assert sensors() == []

    from homeassistant.helpers.dispatcher import async_dispatcher_send

    _answer(coordinator, **_list(HUMIDITY))
    for _ in range(2):
        async_dispatcher_send(hass, coordinator.update_signal)
        await hass.async_block_till_done()
    assert [sensor.name for sensor in sensors()] == ["vlhkost prizemi"]

    _answer(coordinator, **_list())
    assert sensors()[0].available is False
    assert sensors()[0].native_value is None
    await coordinator.async_shutdown()


@pytest.mark.parametrize("code", ["FORBIDDEN", "NOT_FOUND"])
async def test_refusal_does_not_affect_the_unit(hass, code) -> None:
    """Missing access or older firmware only leaves these sensors out."""
    coordinator = _coordinator(hass)
    coordinator._authorized = True
    _answer(coordinator, code=code, error="no", response=None)

    assert coordinator._authorized is True
    assert coordinator._pending_requests == {}
    assert coordinator._trigger_values_ready.is_set()
    coordinator.async_request = AsyncMock()
    await coordinator.async_update()
    assert TRIGGER_VALUES_ENDPOINT not in [
        call.args[0] for call in coordinator.async_request.await_args_list
    ]
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("name", "enabled"),
    [
        ("scenes.default.triggerInputCO2", False),
        ("scenes.default.guideTrigInputCO2", True),
        ("CO2 living", True),
    ],
)
async def test_factory_example_is_disabled_by_default(hass, MockConfigEntry, name, enabled) -> None:
    """The factory example reports a CO2 value with nothing connected."""
    coordinator = _coordinator(hass)
    _answer(coordinator, **_list({
        "active": False, "internalId": 0, "name": name, "request": 25.26, "sceneId": 7,
        "step": 20.0, "triggerId": 1, "unit": "ppm", "value": 861.6,
    }))
    _, sensors = await _sensors(hass, coordinator, MockConfigEntry)
    (sensor,) = sensors()
    assert sensor.entity_registry_enabled_default is enabled
    assert sensor.device_class is SensorDeviceClass.CO2
    assert sensor.unique_id.endswith("-trigger_value_1")
    await coordinator.async_shutdown()


async def test_contact_inputs_are_left_out(hass, MockConfigEntry) -> None:
    """Contacts have no physical unit, even when they report a number."""
    coordinator = _coordinator(hass)
    _answer(
        coordinator,
        **_list({"triggerId": 1, "name": "contact", "unit": "", "value": 0.0}, {"name": "no id"}, None),
    )
    _, sensors = await _sensors(hass, coordinator, MockConfigEntry)
    assert sensors() == []
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("name", "unit", "expected"),
    [
        ("x", "%rH", (SensorDeviceClass.HUMIDITY, "%")),
        ("x", " % RH", (SensorDeviceClass.HUMIDITY, "%")),
        ("vlhkost", "%", (SensorDeviceClass.HUMIDITY, "%")),
        ("damper", "%", (None, "%")),
        ("CO2 hall", "ppm", (SensorDeviceClass.CO2, "ppm")),
        ("VOC", "ppm", (None, "ppm")),
        ("x", "°C", (SensorDeviceClass.TEMPERATURE, "°C")),
        ("umiditate baie", "%", (SensorDeviceClass.HUMIDITY, "%")),
        ("x", "m3/h", (SensorDeviceClass.VOLUME_FLOW_RATE, "m³/h")),
        ("x", "Pa", (SensorDeviceClass.PRESSURE, "Pa")),
        ("x", "V", (SensorDeviceClass.VOLTAGE, "V")),
        ("x", "lx", (None, "lx")),
    ],
)
def test_units(name, unit, expected) -> None:
    """Unit texts map to device classes."""
    assert _trigger_value_type(name, unit) == expected


def test_names() -> None:
    """Built-in names are translation keys, user names stay as they are."""
    assert _trigger_value_name("1", {"name": "scenes.default.triggerInputCO2"}) == "CO2 input"
    assert _trigger_value_name("1", {"name": "scenes.default.guideOther"}) == "guideOther"
    assert _trigger_value_name("1", {"name": "vlhkost 1. patro"}) == "vlhkost 1. patro"
    assert _trigger_value_name("1", {"name": None}) == "Input 1"
