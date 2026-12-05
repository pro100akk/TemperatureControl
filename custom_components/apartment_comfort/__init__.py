"""Apartment Comfort integration."""

from asyncio import CancelledError

from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from .const import PLATFORMS
from .coordinator import ComfortCoordinator
from .export import setup_downloads


async def async_setup_entry(hass, entry):
    setup_downloads(hass)
    coordinator = ComfortCoordinator(hass, entry)
    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.debug.async_close)
    await coordinator.async_restore()
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # Core may log a platform exception and finish the forward normally.
        missing = set(PLATFORMS) - coordinator.prepared_platforms
        if missing:
            raise ConfigEntryNotReady(f"Platforms failed to set up: {', '.join(sorted(missing))}")
        entry.async_on_unload(entry.add_update_listener(_reload))
        coordinator.start()
    except (Exception, CancelledError):
        coordinator.active = False
        await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
        raise


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    # Stop owned equipment before removing the state which tracks ownership.
    if not await entry.runtime_data.async_stop():
        raise ConfigEntryError("Cannot unload while an appliance shutdown is unconfirmed")
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
