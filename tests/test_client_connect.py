"""Tests for connection attempts that are abandoned halfway."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError
from homeassistant.core import HomeAssistant

from custom_components.birdie.client import BirdieBleClient


@pytest.mark.parametrize("error", [None, BleakError("no connection")])
async def test_abandoned_attempt_is_finished_and_released(
    hass: HomeAssistant, error: Exception | None
) -> None:
    """A late connection must not keep the Birdie away from the app."""
    client = BirdieBleClient(hass, "AA:BB:CC:11:22:33", MagicMock(), MagicMock())
    bleak = MagicMock(disconnect=AsyncMock())
    app_closed = asyncio.Event()
    finished = asyncio.Event()

    async def establish(*args: object, **kwargs: object) -> MagicMock:
        await app_closed.wait()
        finished.set()
        if error:
            raise error
        return bleak

    module = "custom_components.birdie.client"
    with (
        patch(f"{module}.close_stale_connections_by_address", AsyncMock()),
        patch(f"{module}.establish_connection", establish),
        patch.object(
            client, "_async_ble_device", AsyncMock(return_value=(MagicMock(), MagicMock(), {}))
        ),
    ):
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await client.async_connect()
        assert not finished.is_set()
        bleak.disconnect.assert_not_called()

        app_closed.set()
        await hass.async_block_till_done(wait_background_tasks=True)

    assert finished.is_set()
    assert bleak.disconnect.await_count == (0 if error else 1)
    assert not client.is_connected
