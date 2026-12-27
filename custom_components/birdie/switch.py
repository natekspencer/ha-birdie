"""Switch platform for the Birdie integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BirdieConfigEntry, BirdieCoordinator
from .entity import BirdieEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BirdieConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Birdie switches."""
    async_add_entities([BirdieConnectionSwitch(entry.runtime_data)])


class BirdieConnectionSwitch(BirdieEntity, SwitchEntity):
    """Switch that releases the Bluetooth connection for the Birdie app."""

    _attr_translation_key = "bluetooth_connection"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: BirdieCoordinator) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, "bluetooth_connection")

    @property
    def available(self) -> bool:
        """Stay available while disconnected, so it can be switched back on."""
        return True

    @property
    def is_on(self) -> bool:
        """Return true when Home Assistant may hold the connection."""
        return self.coordinator.connection_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Take the Bluetooth connection back."""
        await self.coordinator.async_enable_connection()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Release the Bluetooth connection."""
        await self.coordinator.async_disable_connection()
