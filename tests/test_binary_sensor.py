"""Tests for Atrea binary sensors."""

from __future__ import annotations

import pytest
from homeassistant.const import CONF_HOST, CONF_NAME

from custom_components.atrea_amotion import AtreaAMotionCoordinator
from custom_components.atrea_amotion.binary_sensor import async_setup_entry
from custom_components.atrea_amotion.const import DOMAIN


async def _setup(hass, MockConfigEntry, tooltips, data):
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
        {"components": {"externalExchangers": {"preheater": {"tooltips": tooltips}}}}
    )
    coordinator._apply_ui_diagram_data(data)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Atrea",
        data={CONF_NAME: "Atrea", CONF_HOST: "192.0.2.10"},
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"atrea": coordinator}
    entities = []
    await async_setup_entry(hass, entry, entities.extend)
    return entities


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"preheater_active": True}, True),
        ({"preheater_active": False}, False),
        ({"preheater_active": 1}, True),
        ({"preheater_active": 0}, False),
        ({"preheater_active": None}, None),
        ({"preheater_active": "unexpected"}, None),
        ({}, None),
    ],
)
async def test_preheater_active_state(hass, MockConfigEntry, data, expected) -> None:
    """The reported value should map to on, off or unknown."""
    (entity,) = await _setup(hass, MockConfigEntry, ["preheater_active"], data)
    assert entity.entity_description.key == "preheater_active"
    assert entity.is_on is expected


async def test_preheater_active_requires_diagram_scheme(hass, MockConfigEntry) -> None:
    """Units that do not list the variable should not get the entity."""
    assert await _setup(hass, MockConfigEntry, ["preheater_factor"], {"preheater_active": True}) == []
