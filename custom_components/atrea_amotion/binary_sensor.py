"""Binary sensors for Atrea aMotion."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .identity import AtreaAvailability, device_identity, device_info
from .registry_migration import with_compatibility_aliases

# Keys are variables listed by ui_diagram_scheme and reported by ui_diagram_data.
ATREA_DIAGRAM_BINARY_SENSORS: tuple[BinarySensorEntityDescription, ...] = (
    BinarySensorEntityDescription(
        key="preheater_active",
        translation_key="preheater_active",
        icon="mdi:radiator",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
)


async def async_setup_entry(hass, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Set up binary sensors."""
    async_add_entities = with_compatibility_aliases(hass, entry, "binary_sensor", async_add_entities)
    coordinator = hass.data[DOMAIN][entry.entry_id]["atrea"]
    sensor_name = entry.data.get(CONF_NAME) or "atrea"
    async_add_entities(
        [
            AtreaBinarySensor(coordinator, entry, description, sensor_name)
            for description in ATREA_DIAGRAM_BINARY_SENSORS
            if description.key in coordinator.async_capabilities().diagram_fields
        ]
    )


class AtreaBinarySensor(AtreaAvailability, BinarySensorEntity):
    """On/off state reported by the unit."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator,
        entry: ConfigEntry,
        description: BinarySensorEntityDescription,
        sensor_name: str,
    ) -> None:
        self.coordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{device_identity(entry)}-{description.key}"
        self._attr_device_info = device_info(entry, coordinator, sensor_name)
        self._unsubscribe = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates."""
        self._unsubscribe = async_dispatcher_connect(
            self.hass, self.coordinator.update_signal, self._handle_coordinator_update
        )

    async def async_will_remove_from_hass(self) -> None:
        """Disconnect dispatcher listener."""
        if self._unsubscribe is not None:
            self._unsubscribe()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update HA state from coordinator."""
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool | None:
        """Return the reported state, or unknown when it is missing or not boolean-like."""
        value = self.coordinator.value(self.entity_description.key)
        return bool(value) if isinstance(value, (bool, int, float)) else None
