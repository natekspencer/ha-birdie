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
    client = BirdieBleClient(hass, "AA:BB:CC:11:22:33")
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


ADDRESS = "AA:BB:CC:11:22:33"


def _connected(hass: HomeAssistant, disconnect: AsyncMock) -> tuple[BirdieBleClient, MagicMock]:
    client = BirdieBleClient(hass, ADDRESS)
    bleak = MagicMock(is_connected=True, disconnect=disconnect)
    client._client = bleak
    return client, bleak


async def test_late_disconnect_message_keeps_the_current_connection(
    hass: HomeAssistant,
) -> None:
    client, bleak = _connected(hass, AsyncMock())
    client._handle_disconnect(MagicMock())
    assert client.is_connected
    await client.async_disconnect()
    bleak.disconnect.assert_awaited_once()

    client, bleak = _connected(hass, AsyncMock())
    client._handle_disconnect(bleak)
    assert not client.is_connected


async def test_no_second_attempt_while_an_abandoned_one_is_pending(
    hass: HomeAssistant,
) -> None:
    client = BirdieBleClient(hass, ADDRESS)
    client._attempt = asyncio.ensure_future(asyncio.Event().wait())
    with patch.object(client, "_async_ble_device", AsyncMock()) as find:
        assert not await client.async_connect()
    find.assert_not_called()
    client._attempt.cancel()


@pytest.mark.parametrize("error", [BleakError("busy"), TimeoutError(), EOFError()])
async def test_failed_disconnect_is_tried_again(hass: HomeAssistant, error: Exception) -> None:
    client, bleak = _connected(hass, AsyncMock(side_effect=[error, None]))
    await client.async_disconnect()
    assert bleak.disconnect.await_count == 2


async def test_disconnect_that_hangs_gives_up_and_says_so(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    async def hang() -> None:
        await asyncio.Event().wait()

    client, bleak = _connected(hass, AsyncMock(side_effect=hang))
    with patch("custom_components.birdie.client.DISCONNECT_TIMEOUT", 0.01):
        await client.async_disconnect()
    assert bleak.disconnect.await_count == 2
    assert "may still be connected" in caplog.text


async def test_cancelled_disconnect_still_finishes(hass: HomeAssistant) -> None:
    """Unloading cancels a reading, possibly just while it disconnects."""
    go = asyncio.Event()
    finished = False

    async def slow() -> None:
        nonlocal finished
        await go.wait()
        finished = True

    client, bleak = _connected(hass, AsyncMock(side_effect=slow))
    reading = asyncio.ensure_future(client.async_disconnect())
    await asyncio.sleep(0)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading

    # A second disconnect waits for the first instead of starting another.
    unload = asyncio.ensure_future(client.async_disconnect())
    await asyncio.sleep(0)
    assert not unload.done()
    go.set()
    await unload
    assert finished
    bleak.disconnect.assert_awaited_once()
