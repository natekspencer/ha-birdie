"""Birdie Pro firmware 1.7.0+ advertises "Pro-" + the full MAC instead of "Birdie Pro-XX:XX"."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant import config_entries
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.components.bluetooth.match import ble_device_matches
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.birdie.ble import birdie_display_name, is_birdie_name
from custom_components.birdie.const import CONF_NAME, DOMAIN, SILICON_LABS_MANUFACTURER_ID

ADDRESS = "4C:5B:B3:3A:B7:15"
FULL_NAME = "Pro-4C5BB33AB715"
# What 1.7 firmware puts after the Silicon Labs company id: CO2 ppm, big endian.
CO2_ADVERT = b"\x02\x58"
MANIFEST = json.loads(
    (Path(__file__).parents[1] / "custom_components/birdie/manifest.json").read_text()
)


def _service_info(
    name: str, manufacturer_data: dict[int, bytes] | None = None
) -> BluetoothServiceInfoBleak:
    manufacturer_data = (
        {SILICON_LABS_MANUFACTURER_ID: CO2_ADVERT}
        if manufacturer_data is None
        else manufacturer_data
    )
    return BluetoothServiceInfoBleak(
        name=name,
        address=ADDRESS,
        rssi=-60,
        manufacturer_data=manufacturer_data,
        service_data={},
        service_uuids=[],
        source="local",
        device=BLEDevice(ADDRESS, name, None),
        advertisement=AdvertisementData(
            local_name=name,
            manufacturer_data=manufacturer_data,
            service_data={},
            service_uuids=[],
            tx_power=None,
            rssi=-60,
            platform_data=(),
        ),
        connectable=True,
        time=time.monotonic(),
        tx_power=None,
    )


def _manifest_matches(info: BluetoothServiceInfoBleak) -> bool:
    return any(ble_device_matches(matcher, info) for matcher in MANIFEST["bluetooth"])


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (FULL_NAME, True),
        ("Pro-4c5bb33ab715", True),
        ("pro-4c5bb33ab715", False),
        ("Birdie Pro-B7:15", True),
        ("Birdie", True),
        ("Pro-4C5BB33AB71", False),
        ("Pro-4C5BB33AB7155", False),
        ("Pro-Speaker", False),
        ("Pro-4C5BB33AB715-ota", False),
        (None, False),
    ],
)
def test_is_birdie_name(name: str | None, expected: bool) -> None:
    assert is_birdie_name(name) is expected


def test_display_name_is_the_name_before_1_7_0() -> None:
    assert birdie_display_name(FULL_NAME) == "Birdie Pro-B7:15"
    assert birdie_display_name("Pro-4c5bb33ab715") == "Birdie Pro-B7:15"
    assert birdie_display_name("Birdie Pro-B7:15") == "Birdie Pro-B7:15"


def test_manifest_matches_new_and_old_names() -> None:
    assert _manifest_matches(_service_info(FULL_NAME))
    assert _manifest_matches(_service_info("Birdie Pro-B7:15", {}))


def test_manifest_needs_silicon_labs_data_for_pro_names() -> None:
    assert not _manifest_matches(_service_info(FULL_NAME, {}))
    assert not _manifest_matches(_service_info(FULL_NAME, {0x004C: b"\x02\x15"}))


@pytest.fixture
def no_ble_setup() -> object:
    """Do not open real BLE connections when an entry is created."""
    with patch("custom_components.birdie.async_setup_entry", return_value=True) as mock:
        yield mock


@pytest.mark.usefixtures("mock_bluetooth", "no_ble_setup")
async def test_discovery_of_full_name_creates_birdie_pro_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=_service_info(FULL_NAME),
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    assert result["description_placeholders"] == {"name": "Birdie Pro-B7:15"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Birdie Pro-B7:15"
    assert result["data"] == {CONF_ADDRESS: ADDRESS, CONF_NAME: "Birdie Pro-B7:15"}


@pytest.mark.usefixtures("mock_bluetooth", "no_ble_setup")
async def test_discovery_of_other_pro_name_is_refused(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_BLUETOOTH},
        data=_service_info("Pro-Speaker"),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"
