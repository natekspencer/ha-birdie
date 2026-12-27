"""Compatibility shims across supported Home Assistant versions."""

from __future__ import annotations

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback

try:  # Home Assistant 2026.x and later
    from homeassistant.const import UnitOfRatio

    PARTS_PER_MILLION: str = UnitOfRatio.PARTS_PER_MILLION
except ImportError:  # older releases; the old constant is removed in 2027.8
    pass

try:  # newer releases
    from homeassistant.const import UnitOfDensity

    MICROGRAMS_PER_CUBIC_METER: str = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER
except ImportError:  # older releases; the old constant is removed in 2027.8
    pass


@callback
def async_clear_advertisement_history(hass: HomeAssistant, address: str) -> None:
    """Make Home Assistant report the next advertisement even if it is unchanged."""
    # Added in Home Assistant 2026.5. Older releases only report the device again
    # once its previous advertisement has expired.
    if clear := getattr(bluetooth, "async_clear_advertisement_history", None):
        clear(hass, address)
