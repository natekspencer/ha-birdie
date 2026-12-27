"""Birdie Pro battery level: five stages before firmware 1.7.0, percent from 1.7.0."""

from __future__ import annotations

import pytest

from custom_components.birdie.ble import (
    battery_percent,
    parse_characteristic_values,
    parse_known_characteristic,
    version_tuple,
)
from custom_components.birdie.const import (
    BATTERY_LEVEL_CHARACTERISTIC_UUID,
    FIRMWARE_REVISION_CHARACTERISTIC_UUID,
)
from custom_components.birdie.models import BirdieData

ADDRESS = "AA:BB:CC:11:22:33"


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("1.7.0", (1, 7, 0)),
        ("1.10.2", (1, 10, 2)),
        (None, None),
        ("", None),
        ("1.7", None),
        ("1.7.x", None),
    ],
)
def test_version_tuple(version: str | None, expected: tuple[int, int, int] | None) -> None:
    assert version_tuple(version) == expected


@pytest.mark.parametrize("firmware", ["1.7.0", "1.7.3", "1.10.0", "2.0.0"])
@pytest.mark.parametrize("raw", [1, 4, 50, 61, 100])
def test_percent_from_firmware_1_7_0(firmware: str, raw: int) -> None:
    assert battery_percent(raw, firmware) == raw


def test_zero_before_first_measurement_is_unknown() -> None:
    assert battery_percent(0, "1.7.3") is None


@pytest.mark.parametrize("raw", [101, 255])
def test_percent_out_of_range_is_unknown(raw: int) -> None:
    assert battery_percent(raw, "1.7.3") is None


@pytest.mark.parametrize("firmware", ["1.6.6", "1.6.99", "1.4.0", "0.9.0"])
def test_five_stages_before_firmware_1_7_0(firmware: str) -> None:
    assert [battery_percent(raw, firmware) for raw in range(5)] == [100, 75, 50, 25, 0]
    assert battery_percent(50, firmware) is None


@pytest.mark.parametrize("firmware", [None, "", "garbage"])
def test_unknown_firmware_gives_unknown_battery(firmware: str | None) -> None:
    assert battery_percent(0, firmware) is None
    assert battery_percent(61, firmware) is None


def test_no_battery_value_is_unknown() -> None:
    assert battery_percent(None, "1.7.3") is None


def test_battery_characteristic_keeps_raw_byte() -> None:
    assert parse_characteristic_values(BATTERY_LEVEL_CHARACTERISTIC_UUID, b"\x3d") == {
        "battery_raw": 61
    }


def test_battery_before_firmware_version_is_read_correctly_once_known() -> None:
    data = BirdieData(address=ADDRESS).updated(
        **parse_characteristic_values(BATTERY_LEVEL_CHARACTERISTIC_UUID, b"\x03")
    )
    assert data.battery_percent is None

    new = data.updated(
        **parse_characteristic_values(FIRMWARE_REVISION_CHARACTERISTIC_UUID, b"\x01\x07\x03")
    )
    assert new.battery_percent == 3

    old = data.updated(
        **parse_characteristic_values(FIRMWARE_REVISION_CHARACTERISTIC_UUID, b"\x01\x06\x06")
    )
    assert old.battery_percent == 25


def test_battery_log_text_shows_both_formats() -> None:
    assert (
        parse_known_characteristic(BATTERY_LEVEL_CHARACTERISTIC_UUID, b"\x02")
        == "raw 2 (FW 1.7.0+: 2%, older FW: 50%)"
    )


async def test_reconnect_forgets_firmware_it_could_not_read(hass) -> None:
    """After an OTA update the old version must not decide how the battery is read."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.const import CONF_ADDRESS
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.birdie.client import BirdieBleClient
    from custom_components.birdie.const import CONF_NAME, DOMAIN
    from custom_components.birdie.coordinator import BirdieCoordinator

    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_ADDRESS: ADDRESS, CONF_NAME: "Birdie Pro-B7:15"}
    )
    entry.add_to_hass(hass)
    coordinator = BirdieCoordinator(hass, entry)
    reads = [
        {"co2_ppm": 700, "battery_raw": 3, "firmware_version": "1.6.6"},
        {"co2_ppm": 700, "battery_raw": 3},
    ]
    with (
        patch.object(coordinator.client, "async_connect", AsyncMock(return_value=True)),
        patch.object(BirdieBleClient, "is_connected", True),
        patch.object(coordinator.client, "async_read_initial", AsyncMock(side_effect=reads)),
    ):
        await coordinator.async_refresh()
        assert coordinator.data.battery_percent == 25
        await coordinator.async_refresh()
        assert coordinator.data.firmware_version is None
        assert coordinator.data.battery_percent is None


async def test_initial_read_retries_firmware_version_once(hass) -> None:
    from unittest.mock import patch

    from custom_components.birdie.client import BirdieBleClient, BirdieBleError

    client = BirdieBleClient(hass, ADDRESS)
    firmware_reads = 0

    async def read(uuid: str) -> bytes:
        nonlocal firmware_reads
        if uuid == FIRMWARE_REVISION_CHARACTERISTIC_UUID:
            firmware_reads += 1
            if firmware_reads == 1:
                raise BirdieBleError("timeout")
            return b"\x01\x07\x03"
        if uuid == BATTERY_LEVEL_CHARACTERISTIC_UUID:
            return b"\x3d"
        raise BirdieBleError("not in this test")

    with patch.object(client, "_async_read_uuid", side_effect=read):
        values = await client.async_read_initial()

    assert firmware_reads == 2
    assert values == {"battery_raw": 61, "firmware_version": "1.7.3"}
    assert BirdieData(address=ADDRESS).updated(**values).battery_percent == 61
