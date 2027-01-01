"""End-to-end simulations at the asynchronous HA boundary."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_coordinator as adapter
from custom_components.apartment_comfort import coordinator as co
from custom_components.apartment_comfort.engine import Engine, Inputs


class SafetyTests(unittest.IsolatedAsyncioTestCase):
    setUp = adapter.AdapterTests.setUp
    apply_service = adapter.AdapterTests.apply_service

    def zone(self, **config):
        self.entry.options = dict(self.entry.data, control_enabled=True, **config)
        self.c = adapter.running_coordinator(self.hass, self.entry)
        return self.c

    def change(self, entity, new, *, manual=False):
        old = self.states[entity]
        self.states[entity] = new
        new.context = SimpleNamespace(id="change", user_id="user" if manual else None, parent_id=None)
        self.c._changed(SimpleNamespace(data=dict(entity_id=entity, old_state=old, new_state=new)))

    async def test_manual_radiator_pause_stops_owned_floor_only(self):
        c = self.zone(floor_entity="climate.floor", floor_enabled=True, floor_delay_minutes=5,
                      floor_max_minutes=5, heating_available_entity="binary_sensor.heat")
        self.states["binary_sensor.heat"] = adapter.state("off")
        floor = self.states["climate.floor"] = adapter.state("off", hvac_modes=["off", "heat"], temperature=25)
        with patch.object(co, "monotonic", return_value=0) as clock:
            await c.async_tick()
            clock.return_value = 300
            await c.async_tick()
            self.assertEqual(floor.state, "heat")
            self.change("climate.rad", adapter.state("heat", temperature=19), manual=True)
            await asyncio.sleep(0)
            clock.return_value = 600
            await c.async_tick()
        self.assertTrue(c.manual_hold)
        self.assertEqual(floor.state, "off")
        self.assertEqual(self.states["climate.rad"].state, "heat")
        self.assertFalse(c.owned)

    async def test_late_start_after_off_prevents_unload_and_cooling(self):
        c = self.zone(ac_min_off_minutes=0)
        self.hass.services.async_call.side_effect = None
        await c.async_tick()
        await c.async_set_mode("off")
        self.assertIn("climate.rad", c.owned)
        self.assertFalse(await c.async_stop())
        self.states["sensor.room"].state = "26"
        await c.async_set_mode("cool")
        self.assertNotIn("climate.ac", c.owned)
        self.states["climate.rad"] = adapter.state("heat", temperature=22, hvac_modes=["off", "heat"])
        self.hass.services.async_call.side_effect = self.apply_service
        await c.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertNotIn("climate.rad", c.owned)
        self.assertTrue(await c.async_stop())

    async def test_manual_edit_after_pending_start_releases_ownership(self):
        c = self.zone()
        self.hass.services.async_call.side_effect = None
        await c.async_tick()
        self.change("climate.rad", adapter.state("heat", temperature=19), manual=True)
        await asyncio.sleep(0)
        self.assertTrue(await c.async_stop())
        self.assertEqual(self.states["climate.rad"].state, "heat")

    async def test_crash_during_start_keeps_shutdown_guard_on_restore(self):
        c = self.zone()
        snapshots = []

        async def service(*args, **kwargs):
            snapshots.append(c.store.data)

        self.hass.services.async_call.side_effect = service
        await c.async_tick()
        first = snapshots[0]
        self.assertIn("climate.rad", first["pending_starts"])
        restored = self.zone()
        restored.store.data = first
        await restored.async_restore()
        await restored.async_set_mode("off")
        self.assertFalse(await restored.async_stop())
        self.states["climate.rad"] = adapter.state("heat", temperature=22, hvac_modes=["off", "heat"])
        self.hass.services.async_call.side_effect = self.apply_service
        await restored.async_tick()
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertTrue(await restored.async_stop())

    async def test_floor_limit_is_strict_even_with_matching_tolerance(self):
        c = self.zone(floor_entity="climate.floor", floor_max_temperature=27)
        floor = self.states["climate.floor"] = adapter.state("off", hvac_modes=["off", "heat"], temperature=27.01)
        self.hass.services.async_call.side_effect = None
        self.assertFalse(await c._climate("floor_entity", True, "heat", 27))
        self.assertEqual(floor.state, "off")
        self.assertEqual(c.commands.snapshot()["pending"], 1)
        self.assertEqual(c.commands.stats["climate.floor"]["confirmed"], 0)

    async def test_failed_floor_setup_retains_retry_delay_before_claim(self):
        c = self.zone(floor_entity="climate.floor", floor_max_temperature=27)
        self.states["climate.floor"] = adapter.state("off", hvac_modes=["off", "heat"], temperature=31)
        self.hass.services.async_call.side_effect = adapter.FakeError("offline")
        c.store.async_save = AsyncMock(wraps=c.store.async_save)
        for _ in range(3):
            self.assertFalse(await c._climate("floor_entity", True, "heat", 27))
        self.hass.services.async_call.assert_awaited_once()
        self.assertEqual(c.store.async_save.await_count, 2)
        self.assertIsNone(c._floor_started_at)

    async def test_repeated_reads_do_not_turn_two_reports_into_a_trend(self):
        c = self.zone(floor_entity="climate.floor", floor_enabled=True, floor_delay_minutes=5,
                      radiator_temperature_entity="sensor.surface", window_entity="binary_sensor.window")
        self.states["climate.floor"] = adapter.state("off", hvac_modes=["off", "heat"], temperature=25)
        start = datetime.now(timezone.utc)
        with patch.object(co, "monotonic") as clock, patch.object(co.dt_util, "utcnow") as utc:
            for t in range(0, 601, 30):
                clock.return_value = t
                utc.return_value = start + timedelta(seconds=t)
                if t in (0, 480):
                    room = self.states["sensor.room"] = adapter.state("20" if not t else "19.7", unit_of_measurement="°C")
                    room.last_reported = utc.return_value
                await c.async_tick()
        self.assertLessEqual(len(c.engine.room_samples), 2)
        self.assertFalse(c.decision.floor)

    async def test_open_window_during_start_skips_stale_setpoint(self):
        c = self.zone(window_entity="binary_sensor.window")
        self.states["binary_sensor.window"] = adapter.state("off")

        async def service(domain, action, data, **kwargs):
            if data.get("hvac_mode") == "heat":
                self.change("binary_sensor.window", adapter.state("on"))
            await self.apply_service(domain, action, data, **kwargs)
        self.hass.services.async_call.side_effect = service
        await c.async_tick()
        await asyncio.sleep(0)
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertNotIn("set_temperature", [x.args[1] for x in self.hass.services.async_call.await_args_list])

    async def test_slow_notification_does_not_delay_off(self):
        c = self.zone(notifications_enabled=True, notification_service="notify.mobile_app_room")
        c.notifications.pending["cold_room"] = -100000
        self.states["sensor.room"].state = "15"
        started, release = asyncio.Event(), asyncio.Event()

        async def service(domain, action, data, **kwargs):
            if domain == "notify":
                started.set()
                await release.wait()
            else:
                await self.apply_service(domain, action, data, **kwargs)
        self.hass.services.async_call.side_effect = service
        cycle = asyncio.create_task(c.async_tick())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(c.async_set_mode("off"), 1)
            self.assertEqual(self.states["climate.rad"].state, "off")
        finally:
            release.set()
            await cycle
            await c.async_stop()

    async def test_idle_thermostat_no_repeated_storage(self):
        c = self.zone()
        self.states["climate.rad"] = adapter.state("heat", hvac_modes=["heat"], min_temp=5, temperature=5)
        self.states["sensor.room"].state = "23"
        c.store.async_save = AsyncMock(wraps=c.store.async_save)
        c.store.async_delay_save = Mock(wraps=c.store.async_delay_save)
        for _ in range(120):
            await c.async_tick()
        c.store.async_save.assert_not_awaited()
        self.assertLessEqual(c.store.async_delay_save.call_count, 1)
        self.hass.services.async_call.assert_not_awaited()

    async def test_unresponsive_heat_only_valve_backs_off_until_fresh_report(self):
        c = self.zone(ac_min_off_minutes=0)
        c.mode = "cool"
        c.ac_stopped = 0
        self.states["sensor.room"].state = "25.9"
        valve = self.states["climate.rad"] = adapter.state(
            "heat", hvac_modes=["heat"], temperature=29, current_temperature=27, hvac_action="heating",
            min_temp=0, max_temp=35, target_temp_step=1)
        self.hass.services.async_call.side_effect = None
        with patch.object(co, "monotonic") as clock:
            for now in (0, 1, 60, 120, 180, 239, 240, 300, 360, 420, 479, 480, 540, 779):
                clock.return_value = now
                await c.async_tick()
                self.assertIn("climate.rad", c.owned)
                self.assertNotIn("climate.ac", c.owned)
                self.assertFalse(c.radiator_command["confirmed"])
                self.assertEqual(c.radiator_command["setpoint"], 0)
                self.assertEqual(c.radiator_command["reported_setpoint"], 29)
                self.assertEqual(c.radiator_command["last_reported"], valve.last_reported.isoformat())
            calls = self.hass.services.async_call.await_args_list
            self.assertEqual([call.args[2].get("temperature") for call in calls], [0] * 5)
            self.assertTrue(c.commands.issues())
            valve.last_reported += timedelta(seconds=1)
            await c.async_tick()
            self.assertEqual(len(calls), 6)
            clock.return_value = 840
            await c.async_tick()
            self.assertEqual(len(calls), 6)
            # A late acknowledgement between retries should clear the warning
            # without a new command. A still-hot valve must keep blocking AC.
            valve.attributes["temperature"] = 0
            valve.last_reported += timedelta(seconds=1)
            await c.async_tick()
            self.assertTrue(c.radiator_command["confirmed"])
            self.assertNotIn("climate.rad", c.owned)
            self.assertEqual(len(calls), 6)
            self.assertFalse(c.commands.issues())
            self.assertEqual(c.commands.stats["climate.rad"]["timeouts"], 6)
            self.assertEqual(self.states["climate.ac"].state, "off")
            valve.attributes["hvac_action"] = "idle"
            self.hass.services.async_call.side_effect = self.apply_service
            await c.async_tick()
            self.assertEqual(self.states["climate.ac"].state, "cool")

    async def test_standby_delay_does_not_block_changed_request_or_next_stop(self):
        c = self.zone(command_failure_threshold=1)
        self.states["climate.rad"] = adapter.state(
            "heat", hvac_modes=["heat"], temperature=29, min_temp=0, max_temp=35)
        self.hass.services.async_call.side_effect = None
        with patch.object(co, "monotonic") as clock:
            for now, temperature in ((0, "25"), (60, "25"), (61, "20"), (62, "25"),
                                     (122, "25"), (123, "20"), (124, "25")):
                clock.return_value = now
                self.states["sensor.room"].state = temperature
                self.hass.services.async_call.side_effect = adapter.FakeError("offline") if now == 123 else None
                await c.async_tick()
        calls = self.hass.services.async_call.await_args_list
        self.assertEqual([call.args[2]["temperature"] for call in calls], [0, 22, 0, 22, 0])

    async def test_explicit_standby_still_requires_fresh_report_after_pending_start(self):
        c = self.zone(radiator_standby_temperature=7)
        valve = self.states["climate.rad"] = adapter.state(
            "heat", hvac_modes=["heat"], temperature=7, min_temp=0, max_temp=35, target_temp_step=1)
        self.hass.services.async_call.side_effect = None
        await c.async_tick()
        await c.async_set_mode("off")
        self.assertFalse(c.radiator_command["confirmed"])
        self.assertIn("climate.rad", c.owned)
        self.assertFalse(await c.async_stop())
        valve.last_reported += timedelta(seconds=1)
        await c.async_tick()
        self.assertTrue(c.radiator_command["confirmed"])
        self.assertNotIn("climate.rad", c.owned)
        self.assertTrue(await c.async_stop())

    async def test_explicit_standby_respects_native_limits_and_never_raises_lower_setpoint(self):
        for unit, minimum, step, actual, expected in (
            ("°C", 0, 1, 29, 7), ("°C", 0, 0.5, 29, 7.5), ("°C", 8, 1, 29, 8),
            ("°C", 0, 1, 0, 0), ("°F", 32, 1, 82, 45),
        ):
            with self.subTest(unit=unit, minimum=minimum, step=step, actual=actual):
                c = self.zone(radiator_standby_temperature=7.5)
                self.hass.config.units.temperature_unit = unit
                self.states["sensor.room"].state = "25.9"
                valve = self.states["climate.rad"] = adapter.state(
                    "heat", hvac_modes=["heat"], temperature=actual, min_temp=minimum,
                    max_temp=35 if unit == "°C" else 95, target_temp_step=step)
                self.hass.services.async_call.reset_mock()
                await c.async_tick()
                await c.async_tick()
                self.assertEqual(valve.attributes["temperature"], expected)
                self.assertTrue(c.radiator_command["confirmed"])
                self.assertEqual(self.hass.services.async_call.await_count, int(actual != expected))
                self.assertNotIn("climate.rad", c.owned)

    async def test_long_confirmation_and_reported_rounding(self):
        c = self.zone(command_confirmation_seconds=300)
        self.states["climate.rad"] = adapter.state("heat", hvac_modes=["heat"], min_temp=5, temperature=5)
        self.hass.services.async_call.side_effect = None
        c.store.async_save = AsyncMock(wraps=c.store.async_save)
        with patch.object(co, "monotonic") as clock:
            for t in range(0, 601, 30):
                clock.return_value = t
                if t == 270:
                    self.states["climate.rad"].attributes["temperature"] = 22.01
                await c.async_tick()
        self.hass.services.async_call.assert_awaited_once()
        c.store.async_save.assert_awaited_once()

    async def test_band_edges_are_consistent(self):
        e = Engine({"radiator_entity": "climate.rad", "ac_entity": "climate.ac"})
        self.assertTrue(e.evaluate(Inputs(temperature=22.1), 0, override=22.4).radiator)
        self.assertTrue(e.evaluate(Inputs(temperature=22.4), 30, "cool", 22.1).cooling)
        q = self.c.quality
        for t in (0, 60, 120):
            q.observe(t, 22.3, 22, .3, True, None, 30, (), window=False)
        self.assertEqual(q.snapshot()["by_window"]["closed"]["in_band_percent"], 100)
        self.assertEqual(q.snapshot()["overheat_minutes"], 0)
