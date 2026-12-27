"""Tests for reading the Birdie briefly, so the Birdie app can connect in between."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.birdie.const import (
    CONF_NAME,
    DOMAIN,
    SILICON_LABS_MANUFACTURER_ID,
)

ADDRESS = "AA:BB:CC:11:22:33"

pytestmark = pytest.mark.usefixtures("mock_bluetooth")


class FakeClient:
    """Stand-in for BirdieBleClient that records how it is used."""

    def __init__(self, hass: Any, address: str) -> None:
        self.is_connected = False
        self.reachable = True
        self.drops_while_reading = False
        self.hangs = False
        self.connects = 0
        self.co2 = 700
        self.versions = {"firmware_version": "1.7.0", "hardware_version": "1.0.0"}

    async def async_connect(self) -> bool:
        self.connects += 1
        self.is_connected = self.reachable
        return self.is_connected

    async def async_read_initial(self) -> dict[str, Any]:
        if self.hangs:
            await asyncio.Event().wait()
        if self.drops_while_reading:
            self.is_connected = False
            return {"co2_ppm": 9999}
        return {"co2_ppm": self.co2, **self.versions}

    async def async_write_co2_threshold(self, value: int) -> int:
        assert self.is_connected
        return value

    async def async_write_cool_down(self, value: int) -> int:
        assert self.is_connected
        return value

    async def async_disconnect(self) -> None:
        self.is_connected = False


@pytest.fixture(autouse=True)
def fake_client() -> Iterator[None]:
    with patch("custom_components.birdie.coordinator.BirdieBleClient", FakeClient):
        yield


async def _setup(hass: HomeAssistant, heard: bool = True) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: ADDRESS, CONF_NAME: "Birdie Pro"},
        unique_id=ADDRESS,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    if heard:
        _advertise(entry, None)
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _co2(hass: HomeAssistant) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{ADDRESS}_co2")
    assert entity_id
    state = hass.states.get(entity_id)
    assert state
    return state.state


async def _wait(hass: HomeAssistant, freezer: FrozenDateTimeFactory, minutes: float) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_reads_and_releases_at_each_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    client = (await _setup(hass)).runtime_data.client
    assert (client.connects, client.is_connected) == (1, False)
    assert _co2(hass) == "700"

    client.co2 = 900
    await _wait(hass, freezer, 6)
    assert client.connects == 1
    await _wait(hass, freezer, 6)
    assert (client.connects, client.is_connected) == (2, False)
    assert _co2(hass) == "900"


@pytest.mark.parametrize("problem", ["app_connected", "drops"])
async def test_keeps_last_reading_for_an_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, problem: str
) -> None:
    client = (await _setup(hass)).runtime_data.client
    client.reachable = problem != "app_connected"
    client.drops_while_reading = problem == "drops"

    await _wait(hass, freezer, 12)
    assert client.connects == 2
    assert _co2(hass) == "700"
    await _wait(hass, freezer, 60)
    assert _co2(hass) == STATE_UNAVAILABLE

    client.reachable = True
    client.drops_while_reading = False
    await _wait(hass, freezer, 12)
    assert _co2(hass) == "700"


async def test_stuck_read_still_releases(hass: HomeAssistant) -> None:
    coordinator = (await _setup(hass)).runtime_data
    coordinator.client.hangs = True
    with patch("custom_components.birdie.coordinator.SESSION_SECONDS", 0.01):
        await coordinator.async_refresh()
    assert not coordinator.client.is_connected
    assert _co2(hass) == "700"


async def test_settings_connect_only_for_the_write(hass: HomeAssistant) -> None:
    coordinator = (await _setup(hass)).runtime_data
    await coordinator.async_set_co2_threshold(1200)
    assert coordinator.data.co2_threshold_ppm == 1200
    assert (coordinator.client.connects, coordinator.client.is_connected) == (2, False)

    coordinator.client.reachable = False
    with pytest.raises(HomeAssistantError, match="in use by the Birdie app"):
        await coordinator.async_set_cool_down(30)


def _advertise(entry: MockConfigEntry, co2: int | None) -> None:
    data = {} if co2 is None else {SILICON_LABS_MANUFACTURER_ID: co2.to_bytes(2, "big")}
    entry.runtime_data.async_handle_advertisement(SimpleNamespace(manufacturer_data=data))


async def test_new_reading_is_read_when_announced(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    _advertise(entry, 427)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 1

    await _wait(hass, freezer, 1)
    client.co2 = 626
    _advertise(entry, 491)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (client.connects, client.is_connected) == (2, False)
    # The value comes from the Birdie, not from the advertisement.
    assert _co2(hass) == "626"


async def test_each_reading_restarts_the_backup_timer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    await _wait(hass, freezer, 10)
    _advertise(entry, 491)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 2

    await _wait(hass, freezer, 10.5)
    assert client.connects == 2
    await _wait(hass, freezer, 1)
    assert client.connects == 3


async def test_first_reading_waits_until_the_birdie_is_heard(hass: HomeAssistant) -> None:
    clear = "custom_components.birdie.compat.async_clear_advertisement_history"
    with patch(clear) as cleared:
        entry = await _setup(hass, heard=False)
    # A remembered advertisement must not start a reading.
    cleared.assert_called_once_with(hass, ADDRESS)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.client.connects == 0
    assert _co2(hass) == STATE_UNAVAILABLE

    _advertise(entry, 427)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.client.connects == 1
    assert _co2(hass) == "700"


async def test_catches_up_when_the_app_lets_go(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    client.reachable = False
    clear = "custom_components.birdie.coordinator.async_clear_advertisement_history"
    with patch(clear) as cleared:
        await _wait(hass, freezer, 12)
    cleared.assert_called_once_with(hass, ADDRESS)
    assert client.connects == 2

    await _wait(hass, freezer, 1)
    client.reachable = True
    client.co2 = 546
    _advertise(entry, 427)  # Unchanged: measured while the app was connected.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 3
    assert _co2(hass) == "546"

    await _wait(hass, freezer, 1)
    _advertise(entry, 427)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 3


async def test_failed_catch_up_does_not_loop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    client.reachable = False
    await _wait(hass, freezer, 12)
    for _ in range(3):
        await _wait(hass, freezer, 1)
        _advertise(entry, 427)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 3


def _versions(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[str | None, str | None]:
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.sw_version, device.hw_version


async def test_device_page_shows_the_versions(hass: HomeAssistant) -> None:
    entry = await _setup(hass, heard=False)
    assert _versions(hass, entry) == (None, None)

    _advertise(entry, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _versions(hass, entry) == ("1.7.0", "1.0.0")

    # A firmware update shows up at the next reading.
    client = entry.runtime_data.client
    client.versions = {"firmware_version": "1.7.4", "hardware_version": "1.0.0"}
    await entry.runtime_data.async_refresh()
    assert _versions(hass, entry) == ("1.7.4", "1.0.0")

    # Versions that could not be read this time stay as they were.
    client.versions = {}
    await entry.runtime_data.async_refresh()
    assert _versions(hass, entry) == ("1.7.4", "1.0.0")

    # So do they after a restart, before the Birdie is heard again.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.client.connects == 0
    assert _versions(hass, entry) == ("1.7.4", "1.0.0")
