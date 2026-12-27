"""Tests for sharing the Bluetooth connection with the Birdie app."""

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
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.birdie.config_flow import BirdieConfigFlow
from custom_components.birdie.const import (
    CONF_CONNECTION_ENABLED,
    CONF_CONNECTION_MODE,
    CONF_ENTRY_TYPE,
    CONF_NAME,
    CONF_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE_PURIFIER,
    SILICON_LABS_MANUFACTURER_ID,
)

ADDRESS = "AA:BB:CC:11:22:33"
SHARED = {CONF_CONNECTION_MODE: "shared", CONF_UPDATE_INTERVAL: 5}

pytestmark = pytest.mark.usefixtures("mock_bluetooth")


class FakeClient:
    """Stand-in for BirdieBleClient that records how it is used."""

    def __init__(self, hass: Any, address: str, data_callback: Any, disconnect: Any) -> None:
        self.is_connected = False
        self.reachable = True
        self.drops_while_reading = False
        self.hangs = False
        self.connects = 0
        self.notifying = False
        self.co2 = 700

    async def async_connect(self, max_attempts: int = 3) -> bool:
        self.connects += 1
        self.is_connected = self.reachable
        return self.is_connected

    async def async_read_initial(self) -> dict[str, Any]:
        if self.hangs:
            await asyncio.Event().wait()
        if self.drops_while_reading:
            self.is_connected = False
            return {"co2_ppm": 9999}
        return {"co2_ppm": self.co2, "firmware_version": "1.7.0"}

    async def async_start_notify(self) -> None:
        self.notifying = True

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


async def _setup(hass: HomeAssistant, options: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ADDRESS: ADDRESS, CONF_NAME: "Birdie Pro"},
        options=options,
        unique_id=ADDRESS,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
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
    client = (await _setup(hass, SHARED)).runtime_data.client
    assert (client.connects, client.is_connected, client.notifying) == (1, False, False)
    assert _co2(hass) == "700"

    client.co2 = 900
    await _wait(hass, freezer, 3)
    assert client.connects == 1
    await _wait(hass, freezer, 3)
    assert (client.connects, client.is_connected) == (2, False)
    assert _co2(hass) == "900"


@pytest.mark.parametrize("problem", ["app_connected", "drops"])
async def test_keeps_last_reading_for_an_hour(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, problem: str
) -> None:
    client = (await _setup(hass, SHARED)).runtime_data.client
    client.reachable = problem != "app_connected"
    client.drops_while_reading = problem == "drops"

    await _wait(hass, freezer, 6)
    assert client.connects == 2
    assert _co2(hass) == "700"
    await _wait(hass, freezer, 60)
    assert _co2(hass) == STATE_UNAVAILABLE

    client.reachable = True
    client.drops_while_reading = False
    await _wait(hass, freezer, 6)
    assert _co2(hass) == "700"


async def test_advertisements_do_not_connect(hass: HomeAssistant) -> None:
    coordinator = (await _setup(hass, SHARED)).runtime_data
    await coordinator.async_connect_if_expected()
    assert coordinator.client.connects == 1


async def test_stuck_read_still_releases(hass: HomeAssistant) -> None:
    coordinator = (await _setup(hass, SHARED)).runtime_data
    coordinator.client.hangs = True
    with patch("custom_components.birdie.coordinator.SHARED_SESSION_SECONDS", 0.01):
        await coordinator.async_refresh()
    assert not coordinator.client.is_connected
    assert _co2(hass) == "700"


async def test_settings_connect_only_for_the_write(hass: HomeAssistant) -> None:
    coordinator = (await _setup(hass, SHARED)).runtime_data
    await coordinator.async_set_co2_threshold(1200)
    assert coordinator.data.co2_threshold_ppm == 1200
    assert (coordinator.client.connects, coordinator.client.is_connected) == (2, False)

    coordinator.client.reachable = False
    with pytest.raises(HomeAssistantError, match="in use by the Birdie app"):
        await coordinator.async_set_cool_down(30)


async def test_switch_stops_polling(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    coordinator = (await _setup(hass, SHARED)).runtime_data
    await coordinator.async_disable_connection()
    await _wait(hass, freezer, 6)
    assert coordinator.client.connects == 1
    assert _co2(hass) == "700"
    await _wait(hass, freezer, 60)
    assert _co2(hass) == STATE_UNAVAILABLE

    await coordinator.async_enable_connection()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.client.connects == 2
    assert _co2(hass) == "700"


async def test_options_switch_mode_and_keep_the_switch(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {CONF_CONNECTION_ENABLED: True})
    live_client = entry.runtime_data.client
    assert live_client.is_connected

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_CONNECTION_MODE: "shared", CONF_UPDATE_INTERVAL: 1}
        )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CONNECTION_MODE: "shared", CONF_UPDATE_INTERVAL: 10}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.options == {
        CONF_CONNECTION_ENABLED: True,
        CONF_CONNECTION_MODE: "shared",
        CONF_UPDATE_INTERVAL: 10,
    }
    assert not live_client.is_connected
    assert entry.runtime_data.update_interval == timedelta(minutes=10)
    assert not entry.runtime_data.client.is_connected


def test_purifiers_have_no_options() -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTRY_TYPE: ENTRY_TYPE_PURIFIER})
    assert not BirdieConfigFlow.async_supports_options_flow(entry)


def _advertise(entry: MockConfigEntry, co2: int | None) -> None:
    data = {} if co2 is None else {SILICON_LABS_MANUFACTURER_ID: co2.to_bytes(2, "big")}
    entry.runtime_data.async_handle_advertisement(SimpleNamespace(manufacturer_data=data))


async def test_new_reading_is_read_when_announced(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, SHARED)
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


async def test_timer_stays_clear_of_the_next_measurement(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, SHARED)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    await _wait(hass, freezer, 1)
    _advertise(entry, 491)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 2

    await _wait(hass, freezer, 10.5)
    assert client.connects == 2
    await _wait(hass, freezer, 1)
    assert client.connects == 3


async def test_first_advertisement_after_failed_setup_reads(hass: HomeAssistant) -> None:
    with patch.object(FakeClient, "async_connect", return_value=False):
        entry = await _setup(hass, SHARED)
    assert _co2(hass) == STATE_UNAVAILABLE
    async_fire_time_changed(hass)
    _advertise(entry, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _co2(hass) == "700"


async def test_announcement_is_ignored_while_released(hass: HomeAssistant) -> None:
    entry = await _setup(hass, SHARED)
    _advertise(entry, 427)
    await entry.runtime_data.async_disable_connection()
    _advertise(entry, 491)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.client.connects == 1


async def test_catches_up_when_the_app_lets_go(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, SHARED)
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
    entry = await _setup(hass, SHARED)
    client = entry.runtime_data.client
    _advertise(entry, 427)
    client.reachable = False
    await _wait(hass, freezer, 12)
    for _ in range(3):
        await _wait(hass, freezer, 1)
        _advertise(entry, 427)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert client.connects == 3


async def test_first_broadcast_moves_the_running_timer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass, {**SHARED, CONF_UPDATE_INTERVAL: 10})
    _advertise(entry, 427)
    await _wait(hass, freezer, 10.5)
    assert entry.runtime_data.client.connects == 1
    await _wait(hass, freezer, 1)
    assert entry.runtime_data.client.connects == 2
