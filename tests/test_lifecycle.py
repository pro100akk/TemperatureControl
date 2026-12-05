"""Exercise the entry point when Core forwards a partial set of platforms."""

import asyncio
import importlib
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_coordinator as adapter


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    setUp = adapter.AdapterTests.setUp
    apply_service = adapter.AdapterTests.apply_service

    async def test_partial_setup_then_retry(self):
        with patch.dict(sys.modules, {"custom_components.apartment_comfort.export":
                                     SimpleNamespace(setup_downloads=Mock())}):
            integration = importlib.import_module("custom_components.apartment_comfort.__init__")
        self.entry.options = self.entry.data | {"control_enabled": True}
        self.entry.add_update_listener = Mock()
        complete = False

        async def forward(entry, platforms):
            coordinator = entry.runtime_data
            await coordinator.async_set_mode("heat")
            self.hass.services.async_call.assert_not_awaited()
            coordinator.prepared_platforms.add("climate")
            if complete:
                coordinator.prepared_platforms.add("sensor")

        self.hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=forward, async_unload_platforms_or_raise=AsyncMock())
        with self.assertRaisesRegex(integration.ConfigEntryNotReady, "sensor"):
            await integration.async_setup_entry(self.hass, self.entry)
        self.assertFalse(self.entry.runtime_data.active)
        self.hass.config_entries.async_unload_platforms_or_raise.assert_awaited_once()
        self.entry.add_update_listener.assert_not_called()
        self.hass.services.async_call.assert_not_awaited()
        complete = True
        await integration.async_setup_entry(self.hass, self.entry)
        await asyncio.sleep(0)
        self.assertEqual(self.states["climate.rad"].state, "heat")
        await integration.async_unload_entry(self.hass, self.entry)
        self.assertEqual(self.states["climate.rad"].state, "off")
