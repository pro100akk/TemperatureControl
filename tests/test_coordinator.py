"""Adapter tests with a small HA boundary double, not an HA integration test."""

import asyncio
from functools import wraps
from datetime import datetime, timedelta, timezone
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from unittest.mock import patch

import bootstrap  # noqa: F401


def module(name, **attrs):
    obj = ModuleType(name)
    obj.__dict__.update(attrs)
    sys.modules[name] = obj
    return obj


class FakeError(Exception):
    pass


class FakeCoordinator:
    def __init__(self, hass, *args, **kwargs):
        self.hass = hass

    def async_set_updated_data(self, data):
        self.data = data


class FakeStore:
    def __init__(self, *args):
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data

    def async_delay_save(self, callback, delay):
        self.data = callback()


class Converter:
    @staticmethod
    def convert(value, source, target):
        if source not in ("°C", "°F") or target not in ("°C", "°F"):
            raise ValueError("unknown unit")
        if source == target:
            return value
        return value * 9 / 5 + 32 if source == "°C" else (value - 32) * 5 / 9


module("homeassistant")
module("homeassistant.core", callback=lambda f: f, Context=lambda: SimpleNamespace(id="integration-context"))
module("homeassistant.exceptions", HomeAssistantError=FakeError, ConfigEntryError=FakeError,
       ConfigEntryNotReady=type("ConfigEntryNotReady", (FakeError,), {}))
module("homeassistant.helpers")
module("homeassistant.helpers.event", async_track_state_change_event=lambda *a: lambda: None,
       async_track_time_interval=lambda *a: lambda: None)
module("homeassistant.helpers.storage", Store=FakeStore)
module("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=FakeCoordinator)
dt_module = module("homeassistant.util.dt", utcnow=lambda: datetime.now(timezone.utc))
module("homeassistant.util", dt=dt_module)
module("homeassistant.util.unit_conversion", TemperatureConverter=Converter)

from custom_components.apartment_comfort.coordinator import ComfortCoordinator


def state(value, **attrs):
    return SimpleNamespace(state=value, attributes=attrs, last_updated=datetime.now(timezone.utc),
                           last_reported=datetime.now(timezone.utc))


def running_coordinator(hass, entry):
    """Coordinator for tests exercising a zone after platform setup."""
    coordinator = ComfortCoordinator(hass, entry)
    coordinator.active = True
    return coordinator


class AdapterTests(unittest.TestCase):
    async def test_broken_forecast_row_does_not_hide_valid_forecast(self):
        self.c.config["weather_entity"] = "weather.home"
        self.states["weather.home"] = state("sunny", temperature=2)
        now = datetime.now(timezone.utc)
        self.c.weather_rows = [None, {"datetime": None},
                               {"datetime": (now + timedelta(hours=1)).isoformat(), "temperature": 6}]
        with patch.object(dt_module, "utcnow", return_value=now):
            self.assertAlmostEqual(self.c._read().weather_temperature_delta, 2)

    async def test_heat_only_missing_step_uses_confirmable_whole_degrees(self):
        self.temperature_only_radiator(current_temperature=27)
        self.c.inputs.temperature = 25.4
        await self.c._climate("radiator_entity", True, "heat", 25.6)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 28)
        self.assertEqual(self.c.commands.snapshot()["pending"], 0)
        await self.c._climate("radiator_entity", True, "heat", 25.6)
        self.assertEqual(self.hass.services.async_call.await_count, 1)

    async def test_heat_only_honors_explicit_fractional_step_and_limits(self):
        self.temperature_only_radiator(current_temperature=27, target_temp_step=0.5)
        self.c.inputs.temperature = 25.4
        await self.c._climate("radiator_entity", True, "heat", 25.6)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 27.5)
        self.states["climate.rad"].attributes.update(target_temp_step=1, max_temp=28.5)
        await self.c._climate("radiator_entity", True, "heat", 30)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 28.5)

    async def test_invalid_temperature_steps_do_not_crash_control(self):
        for step in (None, 0, -1, float("nan"), float("inf"), "bad", True):
            self.temperature_only_radiator(current_temperature=27, target_temp_step=step)
            self.c.last_commands.clear()
            self.c.inputs.temperature = 25.4
            await self.c._climate("radiator_entity", True, "heat", 25.6)
            self.assertEqual(self.states["climate.rad"].attributes["temperature"], 28)

    async def test_failed_command_backoff_retries_and_allows_shutdown(self):
        self.temperature_only_radiator(temperature=28)
        self.c.owned.add("climate.rad")
        self.hass.services.async_call.side_effect = FakeError("unreachable")
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=100):
            self.assertFalse(await self.c._call("climate.rad", "set_temperature", {"temperature": 29}))
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=159):
            self.assertFalse(await self.c._call("climate.rad", "set_temperature", {"temperature": 29}))
        self.assertEqual(self.hass.services.async_call.await_count, 1)
        self.assertEqual(self.c.commands.stats["climate.rad"]["service_errors"], 1)
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=160):
            self.assertFalse(await self.c._call("climate.rad", "set_temperature", {"temperature": 29}))
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=279):
            self.assertFalse(await self.c._call("climate.rad", "set_temperature", {"temperature": 29}))
            self.assertEqual(self.hass.services.async_call.await_count, 2)
            self.hass.services.async_call.side_effect = self.apply_service
            self.assertTrue(await self.c._off("climate.rad"))
        self.assertEqual(self.hass.services.async_call.await_count, 3)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 5)
        self.assertNotIn("climate.rad", self.c.failed_commands)

    async def test_unavailable_owned_trv_waits_then_uses_minimum_not_off(self):
        self.c.owned.add("climate.rad")
        for unavailable in (None, state("unavailable"), state("unknown")):
            self.states["climate.rad"] = unavailable
            self.assertFalse(await self.c._off("climate.rad"))
        self.hass.services.async_call.assert_not_awaited()
        self.assertIn("climate.rad", self.c.owned)
        self.temperature_only_radiator(temperature=28)
        self.assertTrue(await self.c._off("climate.rad"))
        self.hass.services.async_call.assert_awaited_once_with(
            "climate", "set_temperature", {"entity_id": "climate.rad", "temperature": 5.0}, blocking=True)

    async def test_hot_surface_keeps_fan_on_during_valve_failure_only_with_demand(self):
        self.temperature_only_radiator(temperature=7)
        self.c.config.update(radiator_temperature_entity="sensor.surface",
                             radiator_fan_entity="fan.rad", fan_temperature_source="surface")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.surface"] = state("45", unit_of_measurement="°C")
        self.states["fan.rad"] = state("on", percentage=20)
        self.c.owned.add("fan.rad")
        async def valve_failure(domain, service, data, **kwargs):
            if data["entity_id"] == "climate.rad":
                raise FakeError("unreachable")
            await self.apply_service(domain, service, data, **kwargs)
        self.hass.services.async_call.side_effect = valve_failure
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "on")
        self.assertTrue(self.c.decision.radiator)
        self.assertTrue(any("unreachable" in issue for issue in self.c.issues))
        self.states["sensor.surface"].last_reported -= timedelta(days=1)
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "off")
        self.states["sensor.surface"] = state("45", unit_of_measurement="°C")
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "on")
        self.states["sensor.room"].state = "24"
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "off")

    async def test_command_confirmation_measures_delayed_device_response(self):
        self.hass.services.async_call.side_effect = None
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=100):
            self.assertTrue(await self.c._call("climate.rad", "set_hvac_mode", {"hvac_mode": "heat"}))
        self.assertEqual(self.c.commands.snapshot()["pending"], 1)
        self.states["climate.rad"].state = "heat"
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=105):
            self.c._check_commands()
        self.assertEqual(self.c.commands.snapshot()["pending"], 0)
        self.assertEqual(self.c.commands.stats["climate.rad"]["last_latency_seconds"], 5)
        from custom_components.apartment_comfort.diagnostics import async_get_config_entry_diagnostics
        self.entry.runtime_data = self.c
        report = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertNotIn("climate.rad", str(report))
        self.assertIn("command_confirmation", report)
        self.assertIn("quality", report)

    async def test_debug_captures_cycle_and_failed_command(self):
        from unittest.mock import Mock
        self.c.debug = SimpleNamespace(enabled=True, record=Mock())
        await self.c.async_tick()
        events = self.c.debug.record.call_args_list
        cycle = next(call.kwargs for call in events if call.args == ("cycle",))
        self.assertIn("sensor.room", cycle["devices"])
        self.assertIn("temperature", cycle["inputs"])
        self.assertIn("decision", cycle)
        from custom_components.apartment_comfort.replay import replay_cycle
        import json
        self.assertEqual(replay_cycle(json.loads(json.dumps(cycle)))["differences"], {})
        self.hass.services.async_call.side_effect = FakeError("unreachable")
        self.assertFalse(await self.c._call("climate.rad", "set_hvac_mode", {"hvac_mode": "heat"}))
        result = self.c.debug.record.call_args
        self.assertEqual(result.args, ("command_result",))
        self.assertFalse(result.kwargs["success"])
        self.assertEqual(result.kwargs["error"], "unreachable")
        self.assertFalse(result.kwargs["delivery_failed"])
        self.hass.services.async_call.side_effect = FakeError("ZIGBEE_DELIVERY_FAILED: 3074")
        self.states["climate.rad"].attributes["temperature"] = 22
        self.assertFalse(await self.c._call("climate.rad", "set_temperature", {"temperature": 25}))
        details = self.c.debug.record.call_args.kwargs
        self.assertTrue(details["delivery_failed"])
        self.assertEqual(details["payload"]["temperature"], 25)
        self.assertEqual(details["state"]["attributes"]["temperature"], 22)

    def temperature_only_radiator(self, **attrs):
        self.states["climate.rad"] = state(
            "heat", hvac_modes=["heat"], min_temp=5, max_temp=30,
            **({"temperature": 22} | attrs))
        self.c.config["control_enabled"] = True

    async def test_temperature_only_claims_matching_target_and_stops_at_minimum(self):
        self.temperature_only_radiator()
        await self.c.async_tick()
        self.assertIn("climate.rad", self.c.owned)
        await self.c.async_set_mode("off")
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 5)
        self.assertNotIn("climate.rad", self.c.owned)
        self.hass.services.async_call.assert_awaited_once_with(
            "climate", "set_temperature", {"entity_id": "climate.rad", "temperature": 5.0}, blocking=True)

    async def test_temperature_only_initial_no_demand_sets_minimum(self):
        self.temperature_only_radiator(temperature=28)
        self.states["sensor.room"].state = "24"
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 5)
        await self.c.async_tick()
        self.assertEqual(self.hass.services.async_call.await_count, 1)

    async def test_temperature_only_shutdown_and_sensor_failure(self):
        for stop in (False, True):
            self.setUp()
            self.temperature_only_radiator(temperature=18)
            await self.c.async_tick()
            self.assertEqual(self.states["climate.rad"].attributes["temperature"], 22)
            if stop:
                self.assertTrue(await self.c.async_stop())
            else:
                self.states["sensor.room"].state = "unavailable"
                await self.c.async_tick()
            self.assertEqual(self.states["climate.rad"].attributes["temperature"], 5)

    async def test_temperature_only_requires_confirmed_setpoint_and_retries(self):
        self.temperature_only_radiator()
        self.c.owned.add("climate.rad")
        self.hass.services.async_call.side_effect = None
        self.assertFalse(await self.c._off("climate.rad"))
        self.assertFalse(await self.c._off("climate.rad"))
        self.assertEqual(self.hass.services.async_call.await_count, 1)
        self.assertIn("climate.rad", self.c.owned)
        self.c.last_commands["climate.rad"] = (("heat", 5), -100)
        self.hass.services.async_call.side_effect = self.apply_service
        self.assertTrue(await self.c._off("climate.rad"))

    async def test_temperature_only_invalid_minimum_blocks_heating(self):
        for minimum in (None, "invalid", float("nan"), float("inf")):
            self.temperature_only_radiator()
            self.states["climate.rad"].attributes["min_temp"] = minimum
            self.assertFalse(await self.c._climate("radiator_entity", True, "heat", 22))
        self.hass.services.async_call.assert_not_awaited()

    async def test_temperature_only_cooling_requires_idle_feedback(self):
        for action in (None, "heating", "idle"):
            self.setUp()
            self.temperature_only_radiator(hvac_action=action)
            self.c.mode = "cool"
            self.c.ac_stopped = -100000
            self.states["sensor.room"].state = "27"
            await self.c.async_tick()
            self.assertEqual(self.states["climate.rad"].attributes["temperature"], 5)
            self.assertEqual(self.states["climate.ac"].state, "cool" if action == "idle" else "off")

    async def test_temperature_only_native_minimum_and_manual_hold(self):
        self.temperature_only_radiator()
        self.hass.config.units.temperature_unit = "°F"
        self.states["climate.rad"].attributes["min_temp"] = 41
        self.c.mode = "off"
        self.c.manual_hold = True
        await self.c.async_tick()
        self.hass.services.async_call.assert_not_awaited()
        self.c.manual_hold = False
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 41)
        self.assertEqual(self.c.radiator_command["setpoint"], 5)

    async def test_running_fan_groups_are_adopted_and_set_to_requested_speed(self):
        from custom_components.apartment_comfort.engine import Decision
        from custom_components.apartment_comfort.diagnostics import async_get_config_entry_diagnostics
        fans = ["fan.group_a", "fan.group_b"]
        self.c.config.update(control_enabled=True, radiator_fan_entity=fans)
        self.c.decision = Decision(25.3, "heating", "radiator_priority", fan_percent=30)
        for entity in fans:
            self.states[entity] = state("on", percentage=70)
        await self.c._fan(30)
        self.assertEqual(self.c.issues, [])
        self.assertEqual(self.c.fan_status, "on")
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        self.entry.runtime_data = self.c
        self.c.engine.model.rates["radiator_fan|fans=" + ",".join(fans)] = {"count": 1}
        report = await async_get_config_entry_diagnostics(self.hass, self.entry)
        self.assertEqual(len(report["issues"]), 0)
        self.assertTrue(all(row["owned"] for row in report["radiator_fans"]))
        self.assertEqual(report["radiator_fans"][0]["percentage"], 30)
        self.assertNotIn("fan.group_a", str(report))
        await self.c._fan(30)
        self.assertEqual(self.c.fan_status, "on")
        self.assertTrue(all(self.states[e].attributes["percentage"] == 30 for e in fans))
        self.assertTrue(set(fans) <= self.c.owned)

    async def test_three_fans_run_and_release_independently(self):
        self.c.config["control_enabled"] = True
        fans = ["fan.one", "switch.two", "light.three"]
        self.c.config["radiator_fan_entity"] = fans
        for entity in fans:
            self.states[entity] = state("off")
        await self.c._fan(40)
        self.assertTrue(all(self.states[e].state == "on" for e in fans))
        self.assertEqual(self.states["fan.one"].attributes["percentage"], 40)
        self.assertTrue(set(fans) <= self.c.owned)
        self.assertTrue(self.c._read().radiator_fan)
        await self.c._fan(0)
        self.assertTrue(all(self.states[e].state == "off" for e in fans))
        self.assertFalse(self.c.owned)

    async def test_variable_fans_follow_real_steps_and_small_requests_do_not_chatter(self):
        from custom_components.apartment_comfort.engine import Decision
        self.c.config.update(control_enabled=True, radiator_fan_entity=["fan.fine", "fan.coarse"], night_fan_percent=32)
        self.c.inputs.period = "day"
        self.c.decision = Decision(22, "heating", "radiator_priority", fan_percent=50)
        self.states["fan.fine"] = state("off", percentage_step=1)
        self.states["fan.coarse"] = state("off", percentage_step=100/3)
        await self.c._fan(50)
        self.assertEqual([r["target_percentage"] for r in self.c.fan_details], [50, 66])
        self.hass.services.async_call.reset_mock()
        for request in (49, 50, 49, 51, 53, 54):
            await self.c._fan(request)
        self.hass.services.async_call.assert_not_awaited()
        await self.c._fan(55)
        self.assertEqual(self.hass.services.async_call.await_count, 1)
        self.assertEqual(self.states["fan.fine"].attributes["percentage"], 55)
        self.c.inputs.period = "night"
        await self.c._fan(32)
        self.assertEqual(self.states["fan.fine"].attributes["percentage"], 32)
        self.assertEqual(self.states["fan.coarse"].state, "off")
        self.assertEqual(self.c.fan_status, "on")
        self.c.config["night_fan_percent"] = 31
        await self.c._fan(31)
        self.assertEqual(self.states["fan.fine"].attributes["percentage"], 31)
        await self.c._fan(0)
        self.assertEqual(self.states["fan.fine"].state, "off")

    async def test_unavailable_fan_does_not_block_other_fans(self):
        self.c.config["control_enabled"] = True
        self.c.config["radiator_fan_entity"] = ["fan.missing", "switch.good", "switch.external"]
        self.states["switch.good"] = state("off")
        self.states["switch.external"] = state("on")
        await self.c._fan(40)
        self.assertEqual(self.states["switch.good"].state, "on")
        self.assertIn("switch.external", self.c.owned)
        self.assertIsNone(self.c._read().radiator_fan)
        await self.c._fan(0)
        self.assertEqual(self.states["switch.good"].state, "off")
        self.assertEqual(self.states["switch.external"].state, "off")

    async def test_multiple_fan_ownership_restored_and_watched(self):
        fans = ["switch.one", "switch.two"]
        self.entry.options = self.entry.data | {"radiator_fan_entity": fans}
        for entity in fans:
            self.states[entity] = state("on")
        restored = ComfortCoordinator(self.hass, self.entry)
        restored.store.data = {"owned": fans}
        await restored.async_restore()
        self.assertTrue(all(self.states[e].state == "on" for e in fans))
        with patch("custom_components.apartment_comfort.coordinator.async_track_state_change_event") as track:
            with patch.object(restored, "_request_tick") as request:
                restored.start()
                request.assert_called_once()
            self.assertTrue(set(fans) <= set(track.call_args.args[1]))
        await restored.async_tick()
        self.assertTrue(all(self.states[e].state == "off" for e in fans))

    async def test_pipe_mode_starts_and_stops_relay_from_actual_heating(self):
        self.c.config.update(control_enabled=True, fan_temperature_source="pipe",
                             pipe_temperature_entity="sensor.pipe", radiator_fan_entity="light.fan")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.pipe"] = state("40", unit_of_measurement="°C")
        self.states["light.fan"] = state("off")
        self.states["climate.rad"].attributes["hvac_action"] = "idle"
        await self.c.async_tick()
        self.assertEqual(self.states["light.fan"].state, "off")
        self.states["climate.rad"].attributes["hvac_action"] = "heating"
        await self.c.async_tick()
        self.assertEqual(self.states["light.fan"].state, "on")
        self.assertEqual(self.c.fan_status, "on")
        self.states["climate.rad"].attributes["hvac_action"] = "idle"
        await self.c.async_tick()
        self.assertEqual(self.states["light.fan"].state, "off")
        self.assertEqual(self.c.fan_status, "radiator_not_heating")

    async def test_optional_stale_sensor_does_not_reset_pi_integral(self):
        self.c.config.update(control_enabled=True, controller="pi",
                             outdoor_humidity_entity="sensor.outdoor_humidity")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.room"].state = "21"
        self.states["sensor.outdoor_humidity"] = state("50", unit_of_measurement="%")
        self.states["sensor.outdoor_humidity"].last_reported -= timedelta(days=1)
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=1000):
            await self.c.async_tick()
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=1060):
            await self.c.async_tick()
        self.assertGreater(self.c.engine.pid.integral, 0)
        self.assertIn("outdoor_humidity_entity: stale", self.c.issues)

    async def test_failed_command_still_resets_pi_integral(self):
        self.c.config.update(control_enabled=True, controller="pi")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.room"].state = "21"
        self.hass.services.async_call.side_effect = FakeError("failed")
        await self.c.async_tick()
        self.assertEqual(self.c.engine.pid.integral, 0)
        self.assertIsNone(self.c.engine.pid.previous)

    async def test_external_fan_does_not_erase_primary_pi_history(self):
        self.c.config.update(control_enabled=True, controller="pi",
                             radiator_fan_entity="fan.external",
                             radiator_temperature_entity="sensor.surface")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.room"].state = "21"
        self.states["sensor.surface"] = state("40", unit_of_measurement="°C")
        self.states["fan.external"] = state("on", percentage=20)
        for now in (1000, 1060):
            with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=now):
                await self.c.async_tick()
        self.assertGreater(self.c.engine.pid.integral, 0)
        self.assertFalse(any("externally active" in issue for issue in self.c.issues))
        self.assertIn("fan.external", self.c.owned)
        self.assertGreater(self.states["fan.external"].attributes["percentage"], 20)

    async def test_exhaust_error_does_not_erase_primary_pi_history(self):
        self.c.config.update(control_enabled=True, controller="pi")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.room"].state = "21"
        async def failed_exhaust(*args):
            self.c.issues.append("shower_exhaust_entity: failed")
        with patch.object(self.c, "_exhaust", side_effect=failed_exhaust):
            for now in (1000, 1060):
                with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=now):
                    await self.c.async_tick()
        self.assertGreater(self.c.engine.pid.integral, 0)

    async def test_running_fans_are_stopped_without_heat_demand(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity=["fan.first", "fan.second"])
        for entity in ("fan.first", "fan.second"):
            self.states[entity] = state("on", percentage=20)
        await self.c._fan(0)
        self.assertTrue(all(self.states[e].state == "off" for e in ("fan.first", "fan.second")))
        self.assertFalse(self.c.owned)

    async def test_fan_persists_ownership_once_before_actuation(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.states["fan.rad"] = state("off", percentage=0)
        with patch.object(self.c.store, "async_save", wraps=self.c.store.async_save) as save:
            await self.c._fan(0)
            save.assert_not_awaited()
            save.side_effect = OSError("disk full")
            with self.assertRaises(OSError):
                await self.c._fan(40)
            self.assertNotIn("fan.rad", self.c.owned)
            self.hass.services.async_call.assert_not_awaited()
            save.side_effect = None
            save.reset_mock()
            await self.c._fan(40)
            await self.c._fan(60)
            save.assert_awaited_once()
            self.assertEqual(save.await_args.args[0]["owned"], ["fan.rad"])

    async def test_device_timeout_delays_repeat_and_allows_shutdown(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.states["fan.rad"] = state("on", percentage=20)
        self.hass.services.async_call.side_effect = TimeoutError()
        await self.c._fan(40)
        await self.c._fan(40)
        self.assertIn("fan.rad: TimeoutError", self.c.issues)
        self.hass.services.async_call.assert_awaited_once()
        self.hass.services.async_call.side_effect = self.apply_service
        await self.c._fan(0)
        self.assertEqual(self.states["fan.rad"].state, "off")
        self.assertNotIn("fan.rad", self.c.owned)

    async def test_fan_changes_restore_output_without_manual_hold_or_throttle(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.states["fan.rad"] = state("off", percentage=0)
        await self.c._fan(40)
        for value, percentage, user in (("on", 80, "user"), ("off", 0, None)):
            old = self.states["fan.rad"]
            new = state(value, percentage=percentage)
            new.context = SimpleNamespace(id="external", parent_id=None, user_id=user)
            self.states["fan.rad"] = new
            with patch.object(self.hass, "async_create_task", side_effect=lambda coro, **kw: coro.close()):
                self.c._changed(SimpleNamespace(data={"entity_id": "fan.rad", "old_state": old, "new_state": new}))
            self.assertFalse(self.c.manual_hold)
            await self.c._fan(40)
            self.assertEqual((new.state, new.attributes["percentage"]), ("on", 40))
        self.assertEqual(self.hass.services.async_call.await_count, 3)

    async def test_disabled_fans_remain_available_to_external_control(self):
        self.c.config["radiator_fan_entity"] = "fan.rad"
        for enabled, mode in ((False, "heat"), (True, "off")):
            self.c.config["control_enabled"] = enabled
            self.c.mode = mode
            self.states["fan.rad"] = state("on", percentage=80)
            await self.c._fan(0)
            await self.c._fan(40)
            self.assertEqual(self.states["fan.rad"].attributes["percentage"], 80)
        self.hass.services.async_call.assert_not_awaited()

    async def test_disabling_control_releases_fans_once_then_leaves_them_alone(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.states["fan.rad"] = state("off", percentage=0)
        await self.c._fan(40)
        await self.c.async_set_mode("off")
        self.assertEqual(self.states["fan.rad"].state, "off")
        self.states["fan.rad"].state = "on"
        self.states["fan.rad"].attributes["percentage"] = 80
        self.hass.services.async_call.reset_mock()
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "on")
        self.hass.services.async_call.assert_not_awaited()

    async def test_restart_adopts_running_fan_without_saved_ownership(self):
        self.entry.options = self.entry.data | {"control_enabled": True,
            "radiator_fan_entity": "fan.rad"}
        self.states["sensor.room"].state = "25"
        self.states["fan.rad"] = state("on", percentage=20)
        restored = ComfortCoordinator(self.hass, self.entry)
        await restored.async_restore()
        restored.active = True
        await restored.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "off")

    async def test_manual_climate_change_still_pauses_control(self):
        new = state("heat", temperature=24)
        new.context = SimpleNamespace(id="user-change", user_id="user", parent_id=None)
        with patch.object(self.hass, "async_create_task", side_effect=lambda coro, **kw: coro.close()):
            self.c._changed(SimpleNamespace(data={"entity_id": "climate.rad",
                "old_state": self.states["climate.rad"], "new_state": new}))
        self.assertTrue(self.c.manual_hold)

    async def test_exclusive_fan_control_preserves_failure_backoff(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.states["fan.rad"] = state("on", percentage=20)
        self.hass.services.async_call.side_effect = FakeError("unreachable")
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=1000):
            await self.c._fan(40)
            await self.c._fan(40)
            await self.c._fan(41)
        self.assertEqual(self.hass.services.async_call.await_count, 1)

    async def test_climate_pause_keeps_only_radiator_fans_off(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="fan.rad")
        self.c.manual_hold = True
        self.states["fan.rad"] = state("on", percentage=80)
        self.states["climate.rad"].state = "heat"
        await self.c.async_tick()
        self.assertEqual(self.states["fan.rad"].state, "off")
        self.assertEqual(self.states["climate.rad"].state, "heat")
        self.assertTrue(self.c.manual_hold)

    async def test_compensation_does_not_seize_unowned_or_use_stale_local_sensor(self):
        self.c.inputs.temperature = 25.5
        self.states["climate.rad"].state = "heat"
        self.states["climate.rad"].attributes.update(current_temperature=26, temperature=26)
        self.assertFalse(await self.c._climate("radiator_entity", True, "heat", 26))
        self.hass.services.async_call.assert_not_awaited()
        self.c.owned.add("climate.rad")
        self.states["climate.rad"].last_reported -= timedelta(days=1)
        await self.c._climate("radiator_entity", True, "heat", 26)
        self.assertFalse(self.c.radiator_command["compensation_available"])
        self.assertEqual(self.c.radiator_command["setpoint"], 26)

    async def test_radiator_local_sensor_compensation_and_stop_at_room_target(self):
        self.c.config["control_enabled"] = True
        self.states["sensor.room"].state = "25.5"
        self.states["climate.rad"].attributes.update(current_temperature=26, temperature=26)
        await self.c.async_restore()
        await self.c.async_tick()
        await self.c.async_set_target(26)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 26.5)
        self.assertEqual(self.c.radiator_command["compensation"], 0.5)
        self.states["sensor.room"].state = "26"
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "off")

    async def test_compensation_is_bounded_and_does_not_change_floor_or_ac(self):
        self.c.inputs.temperature = 20
        self.states["climate.rad"].attributes["current_temperature"] = 45
        await self.c._climate("radiator_entity", True, "heat", 22)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 30)
        self.assertEqual(self.c.radiator_command["compensation"], 10)
        self.assertIn("radiator_entity: setpoint limit prevents heat demand", self.c.issues)
        self.c.config["floor_entity"] = "climate.floor"
        self.states["climate.floor"] = state("off", hvac_modes=["off", "heat"], current_temperature=30)
        await self.c._climate("floor_entity", True, "heat", 22)
        self.assertEqual(self.states["climate.floor"].attributes["temperature"], self.c.config["floor_max_temperature"])

    async def test_compensation_fahrenheit_and_disabled(self):
        self.c.inputs.temperature = 25.5
        self.hass.config.units.temperature_unit = "°F"
        self.states["climate.rad"].attributes.update(current_temperature=78.8, min_temp=40, max_temp=90)
        await self.c._climate("radiator_entity", True, "heat", 26)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 80)
        self.c.config["radiator_compensation"] = False
        await self.c._climate("radiator_entity", True, "heat", 26)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 79)

    async def test_missing_or_invalid_local_reading_falls_back(self):
        self.c.inputs.temperature = 20
        for value in (None, float("nan"), "unavailable"):
            self.states["climate.rad"].attributes["current_temperature"] = value
            await self.c._climate("radiator_entity", True, "heat", 22)
            self.assertEqual(self.states["climate.rad"].attributes["temperature"], 22)
            self.assertFalse(self.c.radiator_command["compensation_available"])

    async def test_unchanged_off_devices_do_not_prevent_learning(self):
        self.c.config.update(outdoor_temperature_entity="sensor.outside", radiator_fan_entity="light.fan")
        self.states["sensor.outside"] = state("5", unit_of_measurement="°C")
        self.states["light.fan"] = state("off")
        for key in ("climate.rad", "climate.ac", "light.fan"):
            self.states[key].last_reported -= timedelta(days=2)
        self.c.inputs = self.c._read()
        self.assertEqual(self.c._thermal_regime(), "idle")
        for i in range(14):
            self.c.engine.model.observe(20, 5, self.c._thermal_regime(), i * 300)
        self.assertEqual(self.c.forecast_status, "ready")
        self.assertEqual(self.c.engine.model.forecast(20, 5, 30), 20)
        self.states["light.fan"].state = "unavailable"
        self.assertIsNone(self.c._thermal_regime())

    async def test_window_heating_is_excluded_from_closed_window_forecast(self):
        self.c.config["heat_with_window_open"] = True
        self.c.inputs.window = True
        self.assertIn("|w=True", self.c._thermal_regime())

    async def test_model_uses_actual_action_not_requested_mode(self):
        self.c.inputs = self.c._read()
        self.assertEqual(self.c._thermal_regime(), "idle")
        self.states["climate.rad"].state = "heat"
        self.assertIsNone(self.c._thermal_regime())
        self.states["climate.rad"].attributes["hvac_action"] = "heating"
        self.assertEqual(self.c._thermal_regime(), "radiator")
        self.c.manual_hold = True
        self.assertEqual(self.c._thermal_regime(), "radiator")

    async def test_learned_model_survives_restart(self):
        for i in range(14):
            self.c.engine.model.observe(20 + i / 12, 5, "idle", i * 300)
        saved = self.c._snapshot()
        restored = ComfortCoordinator(self.hass, self.entry)
        restored.store.data = saved
        await restored.async_restore()
        self.assertEqual(restored.engine.model.rates, saved["thermal_model"])

    async def test_pi_setpoint_reaches_appliance(self):
        self.c.config.update(control_enabled=True, controller="pi")
        self.c.engine.config.update(self.c.config)
        self.states["sensor.room"].state = "21"
        await self.c.async_tick()
        self.assertEqual(self.c.decision.demand_percent, 50)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 22.5)

    async def test_changed_equipment_invalidates_model(self):
        for i in range(14):
            self.c.engine.model.observe(20 + i / 12, 5, "idle", i * 300)
        saved = self.c._snapshot()
        self.entry.options = self.entry.data | {"radiator_entity": "climate.replacement"}
        restored = ComfortCoordinator(self.hass, self.entry)
        restored.store.data = saved
        await restored.async_restore()
        self.assertEqual(restored.engine.model.rates, {})

    def setUp(self):
        self.states = {
            "sensor.room": state("20", unit_of_measurement="°C"),
            "input_select.period": state("day"),
            "climate.rad": state("off", hvac_modes=["off", "heat"], min_temp=5, max_temp=30),
            "climate.ac": state("off", hvac_modes=["off", "cool"], min_temp=16, max_temp=30),
        }
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(async_call=AsyncMock(side_effect=self.apply_service)),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
            async_create_task=lambda coro, **kw: asyncio.create_task(coro),
        )
        self.entry = SimpleNamespace(entry_id="test", data={
            "temperature_entity": "sensor.room", "period_entity": "input_select.period",
            "radiator_entity": "climate.rad", "ac_entity": "climate.ac",
        }, options={}, async_on_unload=lambda callback: None,
            async_create_background_task=lambda hass, coro, name, **kw: asyncio.create_task(coro))
        self.c = running_coordinator(self.hass, self.entry)

    async def apply_service(self, domain, service, data, **kwargs):
        s = self.states.get(data["entity_id"])
        if service == "set_hvac_mode":
            s.state = data["hvac_mode"]
        elif service == "set_temperature":
            s.attributes["temperature"] = data["temperature"]
        elif service in ("turn_on", "turn_off"):
            s.state = "on" if service == "turn_on" else "off"
        elif service == "set_percentage":
            s.state = "on" if data["percentage"] else "off"
            s.attributes["percentage"] = data["percentage"]

    async def test_relay_fan_on_off_and_no_speed_commands(self):
        self.c.config["control_enabled"] = True
        for domain in ("switch", "light"):
            entity = f"{domain}.ventiliator"
            self.c.config["radiator_fan_entity"] = entity
            self.states[entity] = state("off")
            self.hass.services.async_call.reset_mock()
            await self.c._fan(30)
            self.assertEqual(self.states[entity].state, "on")
            self.hass.services.async_call.assert_awaited_once_with(
                domain, "turn_on", {"entity_id": entity}, blocking=True)
            await self.c._fan(60)
            self.assertEqual(self.hass.services.async_call.await_count, 1)
            await self.c._fan(0)
            self.assertEqual(self.states[entity].state, "off")
            self.assertNotIn(entity, self.c.owned)

    async def test_external_relay_is_not_seized_when_control_disabled(self):
        self.c.config["radiator_fan_entity"] = "light.ventiliator"
        self.states["light.ventiliator"] = state("on")
        await self.c._fan(30)
        await self.c._fan(0)
        self.hass.services.async_call.assert_not_awaited()

    async def test_fan_speed_control_is_preserved(self):
        self.c.config["control_enabled"] = True
        self.c.config["radiator_fan_entity"] = "fan.radiator"
        self.states["fan.radiator"] = state("off", percentage=0)
        await self.c._fan(30)
        await self.c._fan(60)
        self.assertEqual(self.states["fan.radiator"].attributes["percentage"], 60)
        self.assertEqual(self.hass.services.async_call.await_count, 2)

    async def test_light_exhaust_is_read_without_commands(self):
        self.c.config["shower_exhaust_entity"] = "light.ventiliator"
        self.states["light.ventiliator"] = state("on")
        await self.c.async_tick()
        self.assertTrue(self.c.inputs.shower_exhaust)
        self.hass.services.async_call.assert_not_awaited()

    async def test_window_stops_owned_relay(self):
        self.c.config.update(control_enabled=True, radiator_fan_entity="light.ventiliator",
                             radiator_temperature_entity="sensor.surface", window_entity="binary_sensor.window")
        self.c.engine.config.update(self.c.config)
        self.states.update({"light.ventiliator": state("off"),
                            "sensor.surface": state("40", unit_of_measurement="°C"),
                            "binary_sensor.window": state("off")})
        await self.c.async_tick()
        self.assertEqual(self.states["light.ventiliator"].state, "on")
        self.states["binary_sensor.window"].state = "on"
        await self.c.async_tick()
        self.assertEqual(self.states["light.ventiliator"].state, "off")

    async def test_observation_never_issues_commands(self):
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertTrue(self.c.decision.radiator)
        self.hass.services.async_call.assert_not_awaited()

    async def test_enabled_control_uses_selected_radiator(self):
        self.c.config["control_enabled"] = True
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "heat")
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 22)

    async def test_missing_main_sensor_stops_owned_heat(self):
        self.c.config["control_enabled"] = True
        await self.c.async_restore()
        await self.c.async_tick()
        self.states["sensor.room"].state = "unavailable"
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertEqual(self.c.decision.reason, "temperature_unavailable")

    async def test_external_cooling_blocks_heat(self):
        self.c.config["control_enabled"] = True
        self.states["climate.ac"].state = "cool"
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.hass.services.async_call.assert_not_awaited()

    async def test_cannot_seize_active_external_radiator(self):
        self.c.config["control_enabled"] = True
        self.states["climate.rad"].state = "heat"
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertNotIn("climate.rad", self.c.owned)
        self.hass.services.async_call.assert_not_awaited()

    async def test_stop_requires_confirmation_not_successful_service(self):
        self.c.owned.add("climate.rad")
        self.states["climate.rad"].state = "heat"
        self.hass.services.async_call.side_effect = None
        self.assertFalse(await self.c._off("climate.rad"))
        self.assertIn("climate.rad", self.c.owned)
        self.states["climate.rad"].state = "off"
        self.assertTrue(await self.c._off("climate.rad"))

    async def test_failed_off_retains_ownership(self):
        self.c.owned.add("climate.rad")
        self.states["climate.rad"].state = "heat"
        self.hass.services.async_call.side_effect = FakeError("unreachable")
        self.assertFalse(await self.c._off("climate.rad"))
        self.assertIn("climate.rad", self.c.owned)

    async def test_ac_cooldown_after_restart(self):
        self.c.config["control_enabled"] = True
        self.c.mode = "cool"
        self.states["sensor.room"].state = "25"
        await self.c.async_tick()
        self.assertEqual(self.states["climate.ac"].state, "off")
        self.assertIn("ac_entity: minimum off interval", self.c.issues)

    async def test_manual_override_expires_on_external_period_change(self):
        await self.c.async_restore()
        await self.c.async_tick()
        await self.c.async_set_target(23)
        self.assertEqual(self.c.decision.target, 23)
        self.states["input_select.period"].state = "night"
        await self.c.async_tick()
        self.assertEqual(self.c.decision.target, 20.5)
        self.assertIsNone(self.c.override)

    async def test_manual_hold_does_not_fight_user(self):
        self.c.config["control_enabled"] = True
        self.c.manual_hold = True
        await self.c.async_tick()
        self.hass.services.async_call.assert_not_awaited()

    async def test_stale_temperature_blocks(self):
        self.states["sensor.room"].last_reported -= timedelta(hours=3)
        await self.c.async_tick()
        self.assertIsNone(self.c.inputs.temperature)
        self.assertEqual(self.c.decision.status, "blocked")

    async def test_fahrenheit_input_and_output(self):
        self.states["sensor.room"] = state("68", unit_of_measurement="°F")
        self.hass.config.units.temperature_unit = "°F"
        self.states["climate.rad"].attributes.update(min_temp=40, max_temp=90)
        self.c.config["control_enabled"] = True
        await self.c.async_tick()
        self.assertAlmostEqual(self.c.inputs.temperature, 20)
        self.assertEqual(self.states["climate.rad"].attributes["temperature"], 71.5)

    async def test_unknown_temperature_unit_is_not_assumed_celsius(self):
        self.states["sensor.room"].attributes.clear()
        await self.c.async_tick()
        self.assertIsNone(self.c.inputs.temperature)

    async def test_shutdown_releases_owned_devices(self):
        self.c.config["control_enabled"] = True
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertTrue(await self.c.async_stop())
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertFalse(self.c.active)

    async def test_outage_reserve_starts_single_setpoint_floor_after_blocked_requests(self):
        self.entry.options = dict(self.entry.data, floor_entity="climate.floor", floor_enabled=True,
                                  floor_delay_minutes=0, floor_max_minutes=1, control_enabled=True,
                                  heating_available_entity="binary_sensor.heating")
        self.c = running_coordinator(self.hass, self.entry)
        self.states["binary_sensor.heating"] = state("off")
        floor = self.states["climate.floor"] = state("off", hvac_modes=["off", "heat_cool"])
        for now in (100, 200):
            with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=now):
                await self.c.async_tick()
            self.assertTrue(self.c.decision.floor)
            self.assertIsNone(self.c.engine.floor_since)
            self.assertEqual(floor.state, "off")
        floor.attributes["temperature"] = 32.5
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=300):
            await self.c.async_tick()
        self.assertEqual(floor.state, "heat_cool")
        self.assertEqual(floor.attributes["temperature"], self.c.config["floor_max_temperature"])
        self.assertEqual(self.c.engine.floor_since, 300)
        with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=361):
            await self.c.async_tick()
        self.assertEqual(floor.state, "off")
        self.assertTrue(self.c.engine.floor_locked)

    async def test_floor_limit_waits_for_confirmation_and_rounds_down_in_fahrenheit(self):
        self.c.config.update(floor_entity="climate.floor", floor_max_temperature=27)
        self.hass.config.units.temperature_unit = "°F"
        thermostat = self.states["climate.floor"] = state(
            "off", hvac_modes=["off", "heat_cool"], min_temp=40, max_temp=100,
            temperature=90, target_temp_step=1)
        self.hass.services.async_call.side_effect = None
        for _ in range(2):
            self.assertFalse(await self.c._climate("floor_entity", True, "heat", 26))
        self.hass.services.async_call.assert_awaited_once_with(
            "climate", "set_temperature", {"entity_id": "climate.floor", "temperature": 80}, blocking=True)
        thermostat.attributes["temperature"] = 80
        self.hass.services.async_call.side_effect = self.apply_service
        self.assertTrue(await self.c._climate("floor_entity", True, "heat", 26))
        self.assertEqual(thermostat.state, "heat_cool")
        thermostat.attributes["min_temp"] = 82
        self.assertFalse(await self.c._climate("floor_entity", True, "heat", 26))
        self.assertEqual(thermostat.state, "off")

    async def test_outage_floor_can_start_while_radiator_standby_unconfirmed(self):
        self.temperature_only_radiator()
        self.entry.options = dict(self.entry.data, floor_entity="climate.floor", floor_enabled=True,
                                  heating_available_entity="binary_sensor.heating", floor_delay_minutes=0,
                                  control_enabled=True)
        self.c = running_coordinator(self.hass, self.entry)
        self.states["binary_sensor.heating"] = state("off")
        thermostat = self.states["climate.floor"] = state("off", hvac_modes=["off", "heat"], temperature=32.5)

        async def service(domain, action, data, **kwargs):
            if data["entity_id"] == "climate.rad":
                raise FakeError("unreachable")
            await self.apply_service(domain, action, data, **kwargs)

        self.hass.services.async_call.side_effect = service
        await self.c.async_tick()
        self.assertEqual(thermostat.state, "heat")
        self.assertEqual(thermostat.attributes["temperature"], 27)
        self.assertIn("climate.rad", self.c.owned)

    async def test_falling_room_with_unreachable_valve_and_window(self):
        self.entry.options = dict(self.entry.data, floor_entity="climate.floor", floor_enabled=True,
                                  window_entity="binary_sensor.window", radiator_temperature_entity="sensor.rad",
                                  control_enabled=True)
        self.c = running_coordinator(self.hass, self.entry)
        self.c.owned.add("climate.rad")
        self.states["climate.rad"] = state("unavailable")
        thermostat = self.states["climate.floor"] = state(
            "off", hvac_modes=["off", "heat_cool"], temperature=35, min_temp=0, max_temp=90)
        for minute in range(31):
            self.states["sensor.room"].state = str(20 - minute / 100)
            room = self.states["sensor.room"]
            room.last_reported = room.last_updated + timedelta(minutes=minute)
            with (patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=minute * 60),
                  patch.object(dt_module, "utcnow", return_value=room.last_reported)):
                await self.c.async_tick()
            self.assertEqual(thermostat.state, "off" if minute < 30 else "heat_cool")
        self.assertEqual(thermostat.attributes["temperature"], 27)
        self.assertEqual(self.c.decision.reason, "falling_room_reserve")
        self.states["sensor.room"].state = "unavailable"
        await self.c.async_tick()
        self.assertEqual(thermostat.state, "off")

    async def test_restart_retains_floor_runtime_limit(self):
        from time import time
        self.entry.options = self.entry.data | {"floor_entity": "climate.floor", "floor_enabled": True,
                                                "heating_available_entity": "binary_sensor.heating"}
        self.states["binary_sensor.heating"] = state("off")
        self.c = running_coordinator(self.hass, self.entry)
        self.c.store.data = {"floor_started_at": time() - 4000}
        await self.c.async_restore()
        await self.c.async_tick()
        self.assertTrue(self.c.engine.floor_locked)
        self.assertFalse(self.c.decision.floor)

    async def test_removed_optional_binding_does_not_return_from_entry_data(self):
        self.entry.options = {key: value for key, value in self.entry.data.items() if key != "radiator_entity"}
        self.c = running_coordinator(self.hass, self.entry)
        self.assertNotIn("radiator_entity", self.c.config)


def immediate_coroutine_test(test):
    """Run the boundary doubles with real asyncio deadlines and task scheduling."""
    @wraps(test)
    def wrapped(self):
        return asyncio.run(test(self))
    return wrapped


for _name, _test in list(vars(AdapterTests).items()):
    if _name.startswith("test_"):
        setattr(AdapterTests, _name, immediate_coroutine_test(_test))


class TickSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_bursts_during_a_slow_command_read_latest_state_once(self):
        adapter = AdapterTests()
        adapter.setUp()
        c = adapter.c
        c.config["control_enabled"] = True
        started = asyncio.Event()
        resume = asyncio.Event()
        tasks = []

        def schedule(coro, *, eager_start):
            self.assertFalse(eager_start)
            tasks.append(asyncio.create_task(coro))
            return tasks[-1]

        async def service(domain, action, data, **kwargs):
            started.set()
            await resume.wait()
            await adapter.apply_service(domain, action, data, **kwargs)

        adapter.hass.async_create_task = schedule
        adapter.hass.services.async_call.side_effect = service
        event = SimpleNamespace(data={"entity_id": "sensor.room", "new_state": adapter.states["sensor.room"]})
        for _ in range(50):
            c._changed(event)
        self.assertEqual(len(tasks), 1)
        await asyncio.wait_for(started.wait(), 2)
        try:
            adapter.states["sensor.room"].state = "25"
            for _ in range(50):
                c._changed(event)
                c._request_tick()  # Periodic callback shares the pending pass.
            self.assertEqual(len(tasks), 2)
        finally:
            resume.set()
            await asyncio.gather(*tasks)
        self.assertEqual(c.inputs.temperature, 25)
        self.assertEqual(adapter.states["climate.rad"].state, "off")
        c._request_tick()
        self.assertTrue(await c.async_stop())
        await tasks[-1]
        c._changed(event)
        self.assertEqual(len(tasks), 3)


class WeatherTests(unittest.IsolatedAsyncioTestCase):
    setUp = AdapterTests.setUp
    apply_service = AdapterTests.apply_service

    async def refresh(self):
        self.c._request_weather()
        if self.c._weather_task is not None:
            await self.c._weather_task

    async def test_stalled_weather_allows_heat_shutdown_and_unload(self):
        self.c.config.update(weather_entity="weather.home", control_enabled=True)
        self.states["weather.home"] = state("sunny", temperature=3)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def service(domain, action, data, **kwargs):
            if domain != "weather":
                return await self.apply_service(domain, action, data, **kwargs)
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.hass.services.async_call.side_effect = service
        await asyncio.wait_for(self.c.async_tick(), 2)
        await asyncio.wait_for(started.wait(), 2)
        task = self.c._weather_task
        self.assertEqual(self.states["climate.rad"].state, "heat")
        await asyncio.wait_for(self.c.async_set_mode("off"), 2)
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertIs(task, self.c._weather_task)
        self.assertFalse(task.done())
        self.assertTrue(await self.c.async_stop())
        await asyncio.wait_for(cancelled.wait(), 2)
        self.assertTrue(task.cancelled())

    async def test_weather_timeout_uses_the_retry_delay(self):
        self.c.config["weather_entity"] = "weather.home"
        self.states["weather.home"] = state("sunny")

        async def stalled(*args, **kwargs):
            await asyncio.Future()

        self.hass.services.async_call.side_effect = stalled
        with patch("custom_components.apartment_comfort.coordinator.WEATHER_TIMEOUT_SECONDS", 0):
            await self.refresh()
        self.assertEqual(self.c.weather_error, "TimeoutError")
        await self.refresh()
        self.hass.services.async_call.assert_awaited_once()

    async def test_unavailable_weather_discards_a_late_result(self):
        self.c.config["weather_entity"] = "weather.home"
        self.states["weather.home"] = state("sunny")
        started = asyncio.Event()

        async def late_response(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return {"weather.home": {"forecast": [{"temperature": -10}]}}

        self.hass.services.async_call.side_effect = late_response
        self.c._request_weather()
        await asyncio.wait_for(started.wait(), 2)
        self.states["weather.home"].state = "unavailable"
        await self.refresh()
        self.assertEqual(self.c.weather_rows, [])
        self.assertIsNone(self.c.weather_updated)
        self.states["weather.home"].state = "sunny"
        self.hass.services.async_call.side_effect = None
        self.hass.services.async_call.return_value = {"weather.home": {"forecast": [{"temperature": 3}]}}
        await self.refresh()
        self.assertEqual(self.c.weather_rows, [{"temperature": 3}])

    async def test_weather_waits_for_entity_then_fetches_without_half_hour_delay(self):
        self.c.config["weather_entity"] = "weather.home"
        self.hass.services.async_call.side_effect = None
        self.hass.services.async_call.return_value = {"weather.home": {"forecast": [{"temperature": 2}]}}
        for value in (None, "unknown", "unavailable"):
            if value is not None:
                self.states["weather.home"] = state(value)
            await self.refresh()
        self.hass.services.async_call.assert_not_awaited()
        self.states["weather.home"] = state("sunny")
        await self.refresh()
        self.assertEqual(self.c.weather_rows, [{"temperature": 2}])
        await self.refresh()
        self.assertEqual(self.hass.services.async_call.await_count, 1)

    async def test_weather_failure_retries_after_one_minute_then_uses_normal_interval(self):
        self.c.config["weather_entity"] = "weather.home"
        self.states["weather.home"] = state("sunny")
        self.hass.services.async_call.side_effect = [FakeError("not loaded"),
            {"weather.home": {"forecast": [{"temperature": 3}]}}]
        for now, count in ((1000, 1), (1059, 1), (1060, 2), (1120, 2)):
            with patch("custom_components.apartment_comfort.coordinator.monotonic", return_value=now):
                await self.refresh()
            self.assertEqual(self.hass.services.async_call.await_count, count)
        self.assertEqual(self.c.weather_rows, [{"temperature": 3}])
        self.assertIsNone(self.c.weather_error)

    async def test_invalid_forecast_or_provider_timeout_keeps_local_control_running(self):
        self.c.config.update(weather_entity="weather.home", control_enabled=True)
        self.states["weather.home"] = state("sunny", temperature=3, humidity=70)
        responses = iter(({"weather.home": {"forecast": None}}, TimeoutError("provider timeout")))

        async def service(domain, action, data, **kwargs):
            if domain == "weather":
                response = next(responses)
                if isinstance(response, TimeoutError):
                    raise response
                return response
            await self.apply_service(domain, action, data, **kwargs)

        self.hass.services.async_call.side_effect = service
        for expected_issue in ("invalid hourly forecast", "provider timeout"):
            self.c.weather_updated = None
            await self.c.async_tick()
            await self.c._weather_task
            await self.c.async_tick()
            self.assertTrue(self.c.weather_error)
            self.assertIn(f"weather forecast: {expected_issue}", self.c.issues)
            self.assertEqual(self.c.inputs.outdoor_temperature, 3)
            self.assertTrue(self.c.decision.radiator)
            self.assertEqual(self.states["climate.rad"].state, "heat")
