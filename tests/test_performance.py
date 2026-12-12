"""Verify event ordering, bounded work and deterministic replay."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import test_coordinator as adapter
from custom_components.apartment_comfort import coordinator as co
from custom_components.apartment_comfort.adaptive import ResidualHeat
from custom_components.apartment_comfort.debug_recorder import DebugRecorder
from custom_components.apartment_comfort.engine import Engine, Inputs
from custom_components.apartment_comfort.replay import checkpoint, replay_cycle


class OptimizationTests(unittest.IsolatedAsyncioTestCase):
    setUp = adapter.AdapterTests.setUp
    apply_service = adapter.AdapterTests.apply_service

    async def test_parallel_fans_bounded_and_independent(self):
        names = ["fan.one", "fan.two", "fan.three"]
        self.c.config.update(radiator_fan_entity=names, control_enabled=True)
        for name in names:
            self.states[name] = adapter.state("off", percentage=0)
        started, release = asyncio.Event(), asyncio.Event()
        concurrent = peak = 0

        async def service(domain, action, data, **kwargs):
            nonlocal concurrent, peak
            concurrent += 1
            peak = max(peak, concurrent)
            if concurrent == 2:
                started.set()
            await release.wait()
            concurrent -= 1
            if data["entity_id"] == names[0]:
                raise adapter.FakeError("offline")
            await self.apply_service(domain, action, data, **kwargs)
        self.hass.services.async_call.side_effect = service
        task = asyncio.create_task(self.c._fan(50))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.sleep(0)
            self.assertEqual(peak, 2)
        finally:
            release.set()
            await task
        self.assertEqual([self.states[n].state for n in names], ["off", "on", "on"])
        self.assertIn(names[0], self.c.failed_commands)

    async def test_timeout_and_user_off_preempt_a_stalled_start(self):
        self.c.config.update(control_enabled=True)
        started = asyncio.Event()

        async def service(domain, action, data, **kwargs):
            if data.get("hvac_mode") == "heat":
                started.set()
                await asyncio.Event().wait()
            await self.apply_service(domain, action, data, **kwargs)
        self.hass.services.async_call.side_effect = service
        cycle = asyncio.create_task(self.c.async_tick())
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(self.c.async_set_mode("off"), 1)
        await cycle
        self.assertEqual(self.hass.services.async_call.await_args.args[2]["hvac_mode"], "off")
        self.assertIn("climate.rad", self.c.owned)
        self.states["climate.rad"].last_reported += timedelta(seconds=3)
        await self.c.async_tick()
        self.assertNotIn("climate.rad", self.c.owned)
        self.assertEqual(self.c.timings.snapshot()["event_to_stop"]["samples"], 1)

    async def test_service_timeout_limits_wait_even_if_confirmation_is_long(self):
        self.c.config.update(control_enabled=True, service_timeout_seconds=0.01)

        async def service(*args, **kwargs):
            await asyncio.Event().wait()
        self.hass.services.async_call.side_effect = service
        await asyncio.wait_for(self.c.async_tick(), 1)
        self.assertIn("climate.rad", self.c.owned)
        self.assertIn("climate.rad: TimeoutError", self.c.issues)
        self.assertEqual(self.c.timings.snapshot()["service"]["samples"], 1)

    async def test_weather_reuses_sorted_points_but_refreshes_time_and_units(self):
        self.c.config.update(weather_entity="weather.home")
        weather = self.states["weather.home"] = adapter.state("sunny", temperature=0)
        now = datetime.now(timezone.utc)
        self.c.weather_rows = [{"datetime": (now + timedelta(hours=i)).isoformat(), "temperature": i * 4}
                               for i in (2, 1, 3)]
        with patch.object(co.dt_util, "utcnow", return_value=now) as clock:
            self.assertAlmostEqual(self.c._read().weather_temperature_delta, 2)
            cache = self.c._weather_cache
            clock.return_value += timedelta(minutes=45)
            self.assertAlmostEqual(self.c._read().weather_temperature_delta, 5)
            self.assertIs(cache, self.c._weather_cache)
            weather.attributes["temperature_unit"] = "°F"
            self.assertAlmostEqual(self.c._read().weather_temperature_delta, 5 * 5 / 9)
            self.assertIsNot(cache, self.c._weather_cache)

    async def test_controller_statistics_survive_change_but_not_sensor_replacement(self):
        self.c.config.update(control_enabled=True)
        with patch.object(co, "monotonic", return_value=0) as clock:
            await self.c.async_tick()
            clock.return_value = 60
            await self.c.async_tick()
        self.entry.options = self.entry.data | {"controller": "pid", "control_enabled": True}
        restored = adapter.running_coordinator(self.hass, self.entry)
        restored.store.data = self.c._snapshot()
        await restored.async_restore()
        self.assertEqual(restored.quality.controller_summary()["hysteresis"]["observed_minutes"], 1)
        self.assertIsNone(restored.quality.previous)
        self.entry.options["temperature_entity"] = "sensor.other_room"
        changed = adapter.running_coordinator(self.hass, self.entry)
        changed.store.data = self.c._snapshot()
        await changed.async_restore()
        self.assertEqual(changed.quality.controller_summary(), {})

    async def test_large_model_keeps_cycle_replayable_and_encodes_in_worker(self):
        self.hass.async_add_executor_job = asyncio.to_thread
        self.c.engine.model.rates = {
            "idle" + str(i): dict(rate=0.12345, count=12, mae=0.1, outdoor=-5) for i in range(1500)}
        with TemporaryDirectory() as folder:
            self.hass.config.path = lambda name: str(Path(folder) / name)
            debug = self.c.debug = DebugRecorder(self.hass, "test", self.c.config | {"debug_enabled": True})
            loop_thread = threading.get_ident()
            threads = []
            encode = debug._encode

            def observe(record):
                threads.append(threading.get_ident())
                return encode(record)

            with patch.object(debug, "_encode", side_effect=observe):
                await self.c.async_tick()
                await debug.async_close()
            self.assertEqual(debug.dropped, 0)
            self.assertTrue(threads)
            self.assertNotIn(loop_thread, threads)
            data = json.loads(debug.path.read_text(encoding="utf-8"))["data"]
            self.assertEqual(replay_cycle(data)["differences"], {})
            self.assertNotIn("idle1000", data["thermal_model"])


class PredictionTests(unittest.TestCase):
    def test_coasting_ends_after_ten_minutes_and_survives_replay(self):
        e = Engine({"radiator_entity": "climate.rad", "predictive_heating": True})
        data = Inputs(temperature=21, period="day", radiator_heating=True,
                      forecast_ready=True, residual_rise=.2)
        e.evaluate(data, 0)
        data.temperature = 21.9
        self.assertEqual(e.evaluate(data, 30, predicted_temperature=22.3).reason, "residual_heat")
        saved = checkpoint(e, 300, 21.9)
        d = e.evaluate(data, 300, predicted_temperature=21.9)
        self.assertEqual(d.reason, "residual_heat")
        record = dict(replay=saved, inputs=asdict(data), mode="heat", decision=asdict(d))
        self.assertEqual(replay_cycle(record)["differences"], {})
        self.assertTrue(e.evaluate(data, 630, predicted_temperature=21.9).radiator)

    def test_pre_sleep_follows_external_period_and_respects_override(self):
        e = Engine({"night_ramp_minutes": 30, "pre_sleep_temperature": 23, "night_temperature": 20})
        for minute, expected in ((0, 23), (15, 21.5), (30, 20), (60, 20)):
            data = Inputs(period="pre_sleep", temperature=21, pre_sleep_minutes=minute)
            self.assertEqual(e.evaluate(data, 0).target, expected)
            self.assertEqual(e.evaluate(data, 1, override=24).target, 24)
            self.assertEqual(e.evaluate(data, 2, "cool").target, 23)
        self.assertEqual(Engine({}).evaluate(data, 0).target, 21)

    def test_inertia_learning_needs_real_reports_and_undisturbed_conditions(self):
        r = ResidualHeat()
        for i in range(3):
            data = Inputs(temperature=21.8, radiator_heating=True, temperature_reported=1)
            r.start(data, 0)
            data.temperature, data.temperature_reported = 22.0, 2
            r.observe(data, 300, True)
            data.temperature_reported = 3
            r.observe(data, 600, True)
        self.assertEqual(r.credit, 0.2)
        for invalid in ("window", "floor_heating", "cooking", "ac_cooling"):
            data = Inputs(temperature=21.8, radiator_heating=True)
            r.start(data, 0)
            setattr(data, invalid, True)
            r.observe(data, 30, True)
            self.assertIsNone(r.sample)
        self.assertEqual(len(r.rises), 3)

    def test_predictive_stop_requires_both_evidence_sources_and_replays(self):
        config = {"radiator_entity": "climate.rad", "predictive_heating": True}
        for ready, credit, prediction, stop in ((False, .2, 22.4, False), (True, None, 22.4, False),
                                                (True, .2, 21.9, False), (True, .2, 22.4, True)):
            e = Engine(config)
            data = Inputs(temperature=21, period="day", radiator_heating=True,
                          forecast_ready=ready, residual_rise=credit)
            self.assertTrue(e.evaluate(data, 0).radiator)
            data.temperature = 21.9
            saved = checkpoint(e, 30, prediction)
            d = e.evaluate(data, 30, predicted_temperature=prediction)
            self.assertEqual(d.radiator, not stop)
            record = dict(replay=saved, inputs=asdict(data), mode="heat", decision=asdict(d))
            self.assertEqual(replay_cycle(record)["differences"], {})
            data.temperature = 21.7
            self.assertTrue(e.evaluate(data, 60, predicted_temperature=prediction).radiator)
