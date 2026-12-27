"""Tests for the switch that releases the Bluetooth connection."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import CONF_ADDRESS, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.birdie.const import CONF_CONNECTION_ENABLED, CONF_NAME, DOMAIN

ADDRESS = "AA:BB:CC:11:22:33"

pytestmark = pytest.mark.usefixtures("mock_bluetooth")


class FakeClient:
    """Stand-in for BirdieBleClient without a radio."""

    def __init__(self, hass: Any, address: str, data_callback: Any, disconnect: Any) -> None:
        self.is_connected = False
        self.reachable = True
        self.connects = 0
        self.read_gate: asyncio.Event | None = None
        self.reading = asyncio.Event()

    async def async_connect(self) -> bool:
        self.connects += 1
        self.is_connected = self.reachable
        return self.is_connected

    async def async_read_initial(self) -> dict[str, Any]:
        self.reading.set()
        if self.read_gate:
            await self.read_gate.wait()
        return {"co2_ppm": 700}

    async def async_start_notify(self) -> None:
        assert self.is_connected

    async def async_write_cool_down(self, value: int) -> int:
        return value

    async def async_disconnect(self) -> None:
        self.is_connected = False


@pytest.fixture(autouse=True)
def fake_client() -> Iterator[None]:
    with patch("custom_components.birdie.coordinator.BirdieBleClient", FakeClient):
        yield


async def _setup(hass: HomeAssistant, options: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: ADDRESS, CONF_NAME: "Birdie Pro"},
        options=options or {},
        unique_id=ADDRESS,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{ADDRESS}_{key}")
    assert entity_id
    return entity_id


def _state(hass: HomeAssistant, platform: str, key: str) -> str:
    state = hass.states.get(_entity_id(hass, platform, key))
    assert state
    return state.state


async def _switch(hass: HomeAssistant, action: str) -> None:
    await hass.services.async_call(
        "switch",
        action,
        {"entity_id": _entity_id(hass, "switch", "bluetooth_connection")},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_turning_off_releases_and_on_reconnects(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    assert _state(hass, "switch", "bluetooth_connection") == STATE_ON
    assert _state(hass, "sensor", "co2") == "700"

    await _switch(hass, "turn_off")
    assert not coordinator.client.is_connected
    assert _state(hass, "switch", "bluetooth_connection") == STATE_OFF
    assert _state(hass, "sensor", "co2") == "700"
    with pytest.raises(HomeAssistantError, match="switched off"):
        await coordinator.async_set_cool_down(30)

    # Advertisements and direct attempts must not take the connection back.
    await coordinator.async_connect_if_expected()
    assert not await coordinator.async_connect()
    assert coordinator.client.connects == 1

    await _switch(hass, "turn_on")
    assert coordinator.client.is_connected
    assert _state(hass, "switch", "bluetooth_connection") == STATE_ON
    assert _state(hass, "sensor", "co2") == "700"


async def test_stays_off_after_restart(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {CONF_CONNECTION_ENABLED: False})
    assert entry.runtime_data.client.connects == 0
    assert _state(hass, "switch", "bluetooth_connection") == STATE_OFF


async def test_turning_off_while_connecting_releases(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {CONF_CONNECTION_ENABLED: False})
    client = entry.runtime_data.client
    client.read_gate = asyncio.Event()

    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": _entity_id(hass, "switch", "bluetooth_connection")},
        blocking=True,
    )
    await client.reading.wait()
    await entry.runtime_data.async_disable_connection()
    # Bluetooth finishing the link late is what the coordinator has to undo.
    client.is_connected = True
    client.read_gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not client.is_connected
    assert _state(hass, "sensor", "co2") == STATE_UNAVAILABLE


async def test_turning_on_while_app_connected_waits_for_advertisement(
    hass: HomeAssistant,
) -> None:
    entry = await _setup(hass)
    coordinator = entry.runtime_data
    await _switch(hass, "turn_off")
    coordinator.client.reachable = False

    with patch(
        "custom_components.birdie.coordinator.async_clear_advertisement_history"
    ) as clear:
        await _switch(hass, "turn_on")
    clear.assert_called_once_with(hass, ADDRESS)
    assert _state(hass, "switch", "bluetooth_connection") == STATE_ON
    assert _state(hass, "sensor", "co2") == "700"

    coordinator.client.reachable = True
    await coordinator.async_connect_if_expected()
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "co2") == "700"


@pytest.mark.parametrize("resume", [False, True])
async def test_last_reading_expires_after_an_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, resume: bool
) -> None:
    """The last reading goes after an hour, also when resuming did not succeed."""
    entry = await _setup(hass)
    await _switch(hass, "turn_off")
    entry.runtime_data.client.reachable = False
    if resume:
        await _switch(hass, "turn_on")

    freezer.tick(timedelta(minutes=59))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "co2") == "700"

    freezer.tick(timedelta(minutes=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "co2") == STATE_UNAVAILABLE


async def test_reconnecting_cancels_the_expiry(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    await _switch(hass, "turn_off")
    await _switch(hass, "turn_on")
    freezer.tick(timedelta(hours=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "co2") == "700"

    # An unexpected drop in live mode still shows at once.
    entry.runtime_data.client.is_connected = False
    entry.runtime_data._async_handle_disconnect()
    await hass.async_block_till_done()
    assert _state(hass, "sensor", "co2") == STATE_UNAVAILABLE
