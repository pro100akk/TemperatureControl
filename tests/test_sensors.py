"""Check diagnostic entity values and translations against adapter scenarios."""

import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

import bootstrap  # noqa: F401
import test_coordinator as adapter_tools


class Entity:
    def __init__(self, coordinator, key):
        self.coordinator = coordinator


class SensorTests(unittest.TestCase):
    def setUp(self):
        modules = {}
        for name, attrs in (
            ("homeassistant.components.sensor", {"SensorEntity": type("Sensor", (), {}),
             "SensorDeviceClass": SimpleNamespace(TEMPERATURE="temperature", ENUM="enum")}),
            ("custom_components.apartment_comfort.entity", {"ComfortEntity": Entity}),
        ):
            module = ModuleType(name)
            module.__dict__.update(attrs)
            modules[name] = module
        with patch.dict(sys.modules, modules):
            sys.modules.pop("custom_components.apartment_comfort.sensor", None)
            self.module = importlib.import_module("custom_components.apartment_comfort.sensor")
        adapter = adapter_tools.AdapterTests()
        adapter.setUp()
        self.c = adapter.c
        self.states = adapter.states

    @adapter_tools.immediate_coroutine_test
    async def test_diagnostics_report_missing_forecast_and_surface_sensor(self):
        await self.c.async_tick()
        forecast = self.module.ComfortSensor(self.c, "forecast_status")
        self.assertEqual(forecast.native_value, "estimated")
        self.assertEqual(forecast.extra_state_attributes["required_samples"], 12)
        self.c.config.update(control_enabled=True, radiator_fan_entity="light.fan")
        self.c.engine.config.update(self.c.config)
        self.states["light.fan"] = adapter_tools.state("off")
        await self.c.async_tick()
        fan = self.module.ComfortSensor(self.c, "fan_status")
        self.assertEqual(fan.native_value, "surface_temperature_unavailable")
        self.assertEqual(fan.extra_state_attributes["required_temperature_above"], 22)

    @adapter_tools.immediate_coroutine_test
    async def test_recorder_excludes_large_model_but_keeps_sensor_history(self):
        await self.c.async_tick()
        self.c.engine.model.rates.update({
            f"regime_{i}": dict(rate=1, count=12, mae=0.1, outdoor=-5)
            for i in range(400)
        })
        for key in ("status", "predicted_temperature", "forecast_status"):
            sensor = self.module.ComfortSensor(self.c, key)
            attrs = sensor.extra_state_attributes
            self.assertLess(len(json.dumps(attrs).encode()), 16384)
            self.assertNotIn("regime_399", json.dumps(attrs))
            recorded = {k: v for k, v in attrs.items() if k not in sensor._unrecorded_attributes}
            self.assertLess(len(json.dumps(recorded).encode()), 16384)
            self.assertIn("forecast_status" if key == "status" else "status", recorded)

    def test_diagnostic_states_have_bilingual_translations(self):
        root = Path(__file__).resolve().parents[1] / "custom_components/apartment_comfort/translations"
        for language in ("en", "ru"):
            data = json.loads((root / f"{language}.json").read_text(encoding="utf-8"))
            for key, states in (("forecast_status", self.module.FORECAST_STATUSES),
                                ("device_health", self.module.HEALTH),
                                ("recommendation", self.module.ComfortSensor(self.c, "recommendation")._attr_options),
                                ("fan_status", self.module.FAN_STATUSES)):
                self.assertEqual(set(data["entity"]["sensor"][key]["state"]), set(states))

    def test_attributes_are_safe_before_first_decision(self):
        for key in ("status", "forecast_status", "fan_status", "predicted_temperature",
                    "daily_comfort", "device_health"):
            sensor = self.module.ComfortSensor(self.c, key)
            self.assertIsNone(sensor.native_value)
            self.assertEqual(sensor.extra_state_attributes, {})

    @adapter_tools.immediate_coroutine_test
    async def test_daily_sensor_and_health_blocked_status(self):
        self.c.config["control_enabled"] = True
        self.states["sensor.room"].state = "22"
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=0) as clock:
            await self.c.async_tick()
            clock.return_value = 60
            await self.c.async_tick()
        daily = self.module.ComfortSensor(self.c, "daily_comfort")
        self.assertEqual(daily.native_value, 100)
        self.assertIn(self.c.daily.today, daily.extra_state_attributes["days"])
        health = self.module.ComfortSensor(self.c, "device_health")
        self.assertEqual(health.native_value, "normal")
        self.states["sensor.room"].state = "20"
        self.states["climate.ac"].state = "unavailable"
        await self.c.async_tick()
        self.assertEqual(health.native_value, "lost")
        self.assertEqual(health.extra_state_attributes["devices"]["climate.ac"], "lost")
        self.assertEqual(self.module.ComfortSensor(self.c, "status").native_value, "blocked")
