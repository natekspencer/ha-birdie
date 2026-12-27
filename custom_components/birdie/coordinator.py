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
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .ble import normalize_address
from .client import BirdieBleClient, BirdieBleError
from .compat import async_clear_advertisement_history
from .const import (
    BIRDIE_STATE_VALUES,
    BROADCAST_BACKUP_INTERVAL_MINUTES,
    CONF_CONNECTION_ENABLED,
    CONF_CONNECTION_MODE,
    CONF_NAME,
    CONF_UPDATE_INTERVAL,
    CONNECTION_MODE_SHARED,
    DEFAULT_UPDATE_INTERVAL_MINUTES,
    DOMAIN,
    MAX_READING_AGE_SECONDS,
    SHARED_CONNECT_ATTEMPTS,
    SHARED_SESSION_SECONDS,
    SILICON_LABS_MANUFACTURER_ID,
    UNKNOWN_STATE,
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
    """Coordinate Birdie BLE data for Home Assistant entities."""

    config_entry: BirdieConfigEntry

    def __init__(self, hass: HomeAssistant, entry: BirdieConfigEntry) -> None:
        """Initialize the coordinator."""
        address = normalize_address(entry.data[CONF_ADDRESS])
        name = entry.data.get(CONF_NAME) or entry.title or address
        self.shared = entry.options.get(CONF_CONNECTION_MODE) == CONNECTION_MODE_SHARED
        interval = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL_MINUTES)
        self._timer_interval = timedelta(minutes=interval)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=self._timer_interval if self.shared else None,
        )
        self.address = address
        self.device_name = name
        self.data = BirdieData(address=address, name=name)
        self.client = BirdieBleClient(
            hass,
            address,
            self._async_handle_values,
            self._async_handle_disconnect,
        )
        self._connect_lock = asyncio.Lock()
        self._expected_connected = False
        self._last_reading: datetime | None = None
        self._cancel_expiry: CALLBACK_TYPE | None = None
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
        """Return whether Home Assistant may hold the Bluetooth connection."""
        return self.config_entry.options.get(CONF_CONNECTION_ENABLED, True)

    async def async_enable_connection(self) -> None:
        """Take the Bluetooth connection back."""
        self._store_connection_enabled(True)
        # Connecting can take a minute, for example while the Birdie app still
        # holds the connection, so do not make the caller wait for it.
        self.config_entry.async_create_background_task(
            self.hass, self._async_resume(), f"{DOMAIN} resume {self.address}"
        )

    async def async_disable_connection(self) -> None:
        """Release the Bluetooth connection so another app can use the Birdie."""
        self._store_connection_enabled(False)
        if not self.shared and self.client.is_connected and self.data.available:
            # Live values were current until this moment.
            self._last_reading = dt_util.utcnow()
        self._expected_connected = False
        await self.client.async_disconnect()
        self._schedule_expiry()
        self._set_available(self._reading_is_recent())

    @callback
    def _schedule_expiry(self) -> None:
        """Stop showing the last reading once it is too old."""
        self._stop_expiry()
        if self._last_reading is None:
            return
        age = (dt_util.utcnow() - self._last_reading).total_seconds()
        self._cancel_expiry = async_call_later(
            self.hass, max(0, MAX_READING_AGE_SECONDS - age), self._async_expire
        )

    @callback
    def _async_expire(self, _now: datetime) -> None:
        """Mark the values unavailable if no newer reading has arrived."""
        self._cancel_expiry = None
        if not self.client.is_connected and not self._reading_is_recent():
            self._set_available(False)

    @callback
    def _stop_expiry(self) -> None:
        """Cancel the pending expiry, if any."""
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None

    @callback
    def _store_connection_enabled(self, enabled: bool) -> None:
        """Remember the choice across restarts and update the entities."""
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={**self.config_entry.options, CONF_CONNECTION_ENABLED: enabled},
        )
        self.async_update_listeners()

    async def _async_resume(self) -> None:
        """Connect now, or as soon as the Birdie advertises again."""
        if not await self.async_start() and not self.shared and self.connection_enabled:
            # Advertisements that look the same as before are not reported, so
            # without this the reconnect could be missed.
            async_clear_advertisement_history(self.hass, self.address)

    async def async_start(self) -> bool:
        """Get the first readings, and in live mode stay connected."""
        if self.shared:
            await self.async_refresh()
            return self.data.available
        return await self.async_connect()

    @callback
    def async_handle_advertisement(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Reconnect in live mode; in shared mode, read when there is a new reading."""
        if not self.shared:
            self.hass.async_create_task(self.async_connect_if_expected())
            return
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
            if previous is None:
                self.update_interval = max(
                    self._timer_interval, timedelta(minutes=BROADCAST_BACKUP_INTERVAL_MINUTES)
                )
                if self._listeners:
                    self._schedule_refresh()  # Replace the timer that is already running.
        return previous is not None and broadcast is not None and broadcast != previous

    async def _async_update_data(self) -> BirdieData:
        """Read the Birdie once and release it again (shared mode)."""
        if not self.shared:
            return self.data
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
        """Return whether the last reading may still be shown without a connection."""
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
                async with asyncio.timeout(SHARED_SESSION_SECONDS):
                    if not await self.client.async_connect(SHARED_CONNECT_ATTEMPTS):
                        raise BirdieBleError("not reachable, or in use by the Birdie app")
                    if not self.connection_enabled:
                        raise BirdieBleError("the Bluetooth connection is switched off")
                    yield
            except TimeoutError as err:
                raise BirdieBleError("timed out") from err
            finally:
                await self.client.async_disconnect()

    async def async_connect(self) -> bool:
        """Connect, read initial values, and subscribe to notifications."""
        async with self._connect_lock:
            if not self.connection_enabled:
                return False
            self._expected_connected = True
            if not await self.client.async_connect():
                # After a release, the last reading stays until it is too old.
                self._set_available(self._reading_is_recent())
                return False

            initial_values = await self.client.async_read_initial()
            if not self._expected_connected:
                # Released while the connection was being set up.
                await self.client.async_disconnect()
                return False
            # The firmware may have been updated while disconnected, and it decides
            # how the battery byte is read: never keep a version not read this time.
            initial_values.setdefault("firmware_version", None)
            self._stop_expiry()
            self._last_reading = None
            self._async_handle_values({**initial_values, "available": True})
            await self.client.async_start_notify()
            return True

    async def async_connect_if_expected(self) -> None:
        """Reconnect if this config entry still expects a BLE connection."""
        if self._expected_connected and not self.client.is_connected:
            await self.async_connect()

    async def async_disconnect(self) -> None:
        """Disconnect from the device and mark data unavailable."""
        self._expected_connected = False
        self._stop_expiry()
        await self.client.async_disconnect()
        self._set_available(False)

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
            if self.shared:
                async with self._async_session():
                    read_back = await write(value)
                self._async_handle_values({field: read_back})
                return
            await self._async_ensure_connected()
            read_back = await write(value)
        except BirdieBleError as err:
            raise HomeAssistantError(f"Unable to write {label}: {err}") from err
        self._async_handle_values({field: read_back, "available": True})

    async def _async_ensure_connected(self) -> None:
        """Ensure the BLE client is connected before a write."""
        if not self.connection_enabled:
            raise HomeAssistantError(
                f"The Bluetooth connection to Birdie {self.address} is switched off"
            )
        if self.client.is_connected:
            return
        if not await self.async_connect():
            raise HomeAssistantError(f"Unable to connect to Birdie {self.address}")

    @callback
    def _async_handle_values(self, values: dict[str, Any]) -> None:
        """Merge parsed BLE values into coordinator data."""
        previous_data = self.data
        updated_data = previous_data.updated(**values)
        if "birdie_state" in values:
            _LOGGER.debug(
                (
                    "Birdie state coordinator update for %s: %s -> %s; "
                    "co2=%s ppm threshold=%s ppm alarm=%s available=%s"
                ),
                self.address,
                _state_value(previous_data.birdie_state),
                _state_value(updated_data.birdie_state),
                updated_data.co2_ppm,
                updated_data.co2_threshold_ppm,
                updated_data.co2_alarm,
                updated_data.available,
            )
        self.async_set_updated_data(updated_data)

    @callback
    def _async_handle_disconnect(self) -> None:
        """Mark the device unavailable after an unexpected disconnect."""
        if self.shared:
            return  # The poll that was interrupted decides.
        self._set_available(False)

    @callback
    def _set_available(self, available: bool) -> None:
        """Update availability while preserving the latest values."""
        if self.data.available == available:
            return
        self.async_set_updated_data(self.data.updated(available=available))


def _state_value(state: int | None) -> str:
    """Return a readable Birdie state for debug logging."""
    if state is None:
        return UNKNOWN_STATE
    return BIRDIE_STATE_VALUES.get(state, UNKNOWN_STATE)
