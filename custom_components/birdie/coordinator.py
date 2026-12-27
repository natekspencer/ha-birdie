"""Coordinator for the Birdie integration."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .ble import normalize_address
from .client import BirdieBleClient, BirdieBleError
from .compat import async_clear_advertisement_history
from .const import (
    CONF_CONNECTION_ENABLED,
    CONF_NAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    MAX_READING_AGE_SECONDS,
    SESSION_SECONDS,
    SILICON_LABS_MANUFACTURER_ID,
)
from .models import BirdieData

_LOGGER = logging.getLogger(__name__)


class _ManualUpdateFilter(logging.Filter):
    """Suppress noisy DataUpdateCoordinator debug updates."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Filter only the automatic coordinator data update debug line."""
        return not (
            record.msg == "Manually updated %s data" and record.args == (DOMAIN,)
        )


_LOGGER.addFilter(_ManualUpdateFilter())


BirdieConfigEntry = ConfigEntry["BirdieCoordinator"]


class BirdieCoordinator(DataUpdateCoordinator[BirdieData]):
    """Read the Birdie when it has measured, and leave it free in between.

    A Birdie accepts one Bluetooth connection at a time, so holding it would
    lock out the Birdie app.
    """

    config_entry: BirdieConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BirdieConfigEntry) -> None:
        """Initialize the coordinator."""
        address = normalize_address(entry.data[CONF_ADDRESS])
        name = entry.data.get(CONF_NAME) or entry.title or address
        interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_MINUTES)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=interval),
        )
        self.address = address
        self.device_name = name
        self.data = BirdieData(address=address, name=name)
        self.client = BirdieBleClient(hass, address)
        self._connect_lock = asyncio.Lock()
        self._last_reading: datetime | None = None
        self._broadcast: bytes | None = None
        self._missed_reading = False
        self._catching_up = False

    @property
    def model(self) -> str:
        """Return the best known model name."""
        if self.device_name.startswith("Birdie Pro"):
            return "Birdie Pro"
        return "Birdie"

    @property
    def connection_enabled(self) -> bool:
        """Return whether Home Assistant may connect to the Birdie."""
        return self.config_entry.options.get(CONF_CONNECTION_ENABLED, True)

    async def async_enable_connection(self) -> None:
        """Allow connections again, and read the Birdie now."""
        self._store_connection_enabled(True)
        # Connecting can take a minute, for example while the Birdie app still
        # holds the connection, so do not make the caller wait for it.
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), f"{DOMAIN} resume {self.address}"
        )

    async def async_disable_connection(self) -> None:
        """Stop connecting, so another app can use the Birdie undisturbed."""
        self._store_connection_enabled(False)
        await self.client.async_disconnect()

    @callback
    def _store_connection_enabled(self, enabled: bool) -> None:
        """Remember the choice across restarts and update the entities."""
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={**self.config_entry.options, CONF_CONNECTION_ENABLED: enabled},
        )
        self.async_update_listeners()

    async def async_start(self) -> bool:
        """Get the first reading and return whether that worked."""
        await self.async_refresh()
        return self.data.available

    @callback
    def async_handle_advertisement(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Read the Birdie when it has a new reading or is back after a missed one."""
        announced = self._is_new_reading(service_info)
        if not self.connection_enabled:
            return
        if self._missed_reading:
            self._missed_reading = False
            self._catching_up = True
            _LOGGER.debug("Birdie %s is back after a missed reading", self.address)
        elif announced:
            _LOGGER.debug("Birdie %s announced a new reading", self.address)
        if announced or self._catching_up:
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} read {self.address}"
            )

    @callback
    def _is_new_reading(self, service_info: BluetoothServiceInfoBleak) -> bool:
        """Return whether the Birdie advertises that it has measured again.

        The advertised CO2 is only a cue. It misses measurements made while
        something was connected, so the values themselves are always read.
        """
        previous = self._broadcast
        broadcast = service_info.manufacturer_data.get(SILICON_LABS_MANUFACTURER_ID)
        if broadcast is not None:
            self._broadcast = broadcast
        return previous is not None and broadcast is not None and broadcast != previous

    async def _async_update_data(self) -> BirdieData:
        """Read the Birdie once and release it again."""
        values: dict[str, Any] = {}
        catching_up, self._catching_up = self._catching_up, False
        try:
            async with self._async_session():
                values = await self.client.async_read_initial()
                if not self.client.is_connected or "co2_ppm" not in values:
                    raise BirdieBleError("the connection was lost while reading")
        except BirdieBleError as err:
            # Expected while the Birdie app is connected; the next poll retries.
            _LOGGER.debug("No new reading from Birdie %s: %s", self.address, err)
            values = {}
            # Read as soon as the Birdie is heard again, which is when the app lets
            # go of it. If that fails too, wait for the next announcement or timer
            # instead of trying over and over.
            self._missed_reading = self.connection_enabled and not catching_up
            if self._missed_reading:
                async_clear_advertisement_history(self.hass, self.address)
        else:
            self._missed_reading = False
            self._last_reading = dt_util.utcnow()
            values.setdefault("firmware_version", None)
            _LOGGER.debug(
                "Read Birdie %s and released it: co2=%s ppm", self.address, values["co2_ppm"]
            )
        return self.data.updated(**values, available=self._reading_is_recent())

    def _reading_is_recent(self) -> bool:
        """Return whether the last reading may still be shown."""
        return self._last_reading is not None and (
            dt_util.utcnow() - self._last_reading
        ) < timedelta(seconds=MAX_READING_AGE_SECONDS)

    @asynccontextmanager
    async def _async_session(self) -> AsyncIterator[None]:
        """Connect for one short exchange and always release the Birdie after it."""
        async with self._connect_lock:
            if not self.connection_enabled:
                raise BirdieBleError("the Bluetooth connection is switched off")
            try:
                async with asyncio.timeout(SESSION_SECONDS):
                    if not await self.client.async_connect():
                        raise BirdieBleError("not reachable, or in use by the Birdie app")
                    if not self.connection_enabled:
                        raise BirdieBleError("the Bluetooth connection is switched off")
                    yield
            except TimeoutError as err:
                raise BirdieBleError("timed out") from err
            finally:
                await self.client.async_disconnect()

    async def async_disconnect(self) -> None:
        """Disconnect from the device and mark data unavailable."""
        await self.client.async_disconnect()
        if self.data.available:
            self.async_set_updated_data(self.data.updated(available=False))

    async def async_set_co2_threshold(self, value: int) -> None:
        """Write CO2 threshold, read it back, and update coordinator data."""
        if not 400 <= value <= 5000:
            raise HomeAssistantError("CO2 threshold must be between 400 and 5000 ppm")
        await self._async_write(
            self.client.async_write_co2_threshold, value, "co2_threshold_ppm", "CO2 threshold"
        )

    async def async_set_cool_down(self, value: int) -> None:
        """Write cool down minutes, read it back, and update coordinator data."""
        if not 1 <= value <= 240:
            raise HomeAssistantError("Cool down period must be between 1 and 240 minutes")
        await self._async_write(
            self.client.async_write_cool_down, value, "cool_down_minutes", "cool down period"
        )

    async def _async_write(
        self, write: Callable[[int], Awaitable[int]], value: int, field: str, label: str
    ) -> None:
        """Write a setting and store the value the Birdie reports back."""
        try:
            async with self._async_session():
                read_back = await write(value)
        except BirdieBleError as err:
            raise HomeAssistantError(f"Unable to write {label}: {err}") from err
        self.async_set_updated_data(self.data.updated(**{field: read_back}))
