"""Run against the official HA Core image with an isolated, virtual radiator."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import patch

from homeassistant import bootstrap
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.runner import RuntimeConfig, create_event_loop


async def check_entry(config_dir):
    hass = await bootstrap.async_setup_hass(RuntimeConfig(config_dir=config_dir, skip_pip=True))
    assert hass is not None
    try:
        hass.states.async_set("sensor.test_room", "20", {"unit_of_measurement": "°C"})
        hass.states.async_set("sensor.test_period", "day")
        await hass.async_start()
        await hass.async_block_till_done()
        radiator = "climate.test_radiator"
        assert hass.states.get(radiator).state == "off"
        entry = ConfigEntry(
            domain="apartment_comfort", title="Test room", source="user",
            version=1, minor_version=1, unique_id=None, options={}, subentries_data=(),
            discovery_keys=MappingProxyType({}),
            data={"name": "Test room", "temperature_entity": "sensor.test_room",
                  "period_entity": "sensor.test_period", "radiator_entity": radiator,
                  "control_enabled": True},
        )
        with patch("custom_components.apartment_comfort.sensor.async_setup_entry",
                   side_effect=RuntimeError("test platform failure")):
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.SETUP_RETRY, entry.state
            assert hass.states.get(radiator).state == "off"

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED, entry.state
        assert entry.runtime_data.inputs.temperature == 20
        assert hass.states.get(radiator).state == "heat"
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(radiator).state == "off"
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    with TemporaryDirectory() as config_dir:
        folder = Path(config_dir)
        (folder / "custom_components").symlink_to(
            Path(__file__).resolve().parents[1] / "custom_components", target_is_directory=True)
        (folder / "configuration.yaml").write_text(
            "homeassistant:\n  latitude: 0\n  longitude: 0\n  elevation: 0\n"
            "  time_zone: UTC\n  unit_system: metric\n  currency: USD\n  country: US\n"
            "http:\ninput_boolean:\n  test_heater:\nclimate:\n"
            "  - platform: generic_thermostat\n    name: Test radiator\n"
            "    heater: input_boolean.test_heater\n    target_sensor: sensor.test_room\n"
            "    initial_hvac_mode: 'off'\n    target_temp: 18\n", encoding="utf-8")
        asyncio.run(check_entry(config_dir), loop_factory=create_event_loop)
