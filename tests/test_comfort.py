"""Cross-cycle regressions and scenarios for adaptive comfort control."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

import test_coordinator as adapter
import test_control_safety as safety
from custom_components.apartment_comfort import coordinator as co
from custom_components.apartment_comfort.adaptive import ThermalModel
from custom_components.apartment_comfort.const import DEFAULTS
from custom_components.apartment_comfort.daily import DailyReports
from custom_components.apartment_comfort.engine import Engine, Inputs
from custom_components.apartment_comfort.monitoring import CommandMonitor, QualityMetrics
from custom_components.apartment_comfort.replay import checkpoint, replay_cycle
from custom_components.apartment_comfort.trends import VentilationTrends


def verify_replay(test, engine, data, now, predicted=None):
    before = checkpoint(engine, now, predicted)
    d = engine.evaluate(data, now, predicted_temperature=predicted)
    record = dict(replay=before, inputs=asdict(data), mode="heat", decision=asdict(d))
    test.assertEqual(replay_cycle(json.loads(json.dumps(record)))["differences"], {})
    return d


class ControlTests(unittest.IsolatedAsyncioTestCase):
    setUp = adapter.AdapterTests.setUp
    apply_service = adapter.AdapterTests.apply_service
    zone = safety.SafetyTests.zone
    change = safety.SafetyTests.change

    async def test_external_ac_stops_owned_radiator_and_fan_without_seizing_ac(self):
        c = self.zone(radiator_fan_entity="fan.rad", radiator_temperature_entity="sensor.surface")
        self.states["sensor.surface"] = adapter.state("40", unit_of_measurement="°C")
        self.states["fan.rad"] = adapter.state("off", percentage=0)
        await c.async_tick()
        self.assertEqual(c.owned, {"climate.rad", "fan.rad"})
        self.change("climate.ac", adapter.state("cool", hvac_action="cooling"))
        await asyncio.sleep(0)
        await c.async_tick()
        self.assertTrue(c.interlock)
        self.assertIn("interlock", c.notifications.conditions())
        self.assertNotIn("response:radiator_entity", c.notifications.conditions())
        self.assertEqual(self.states["climate.rad"].state, "off")
        self.assertEqual(self.states["fan.rad"].state, "off")
        self.assertEqual(self.states["climate.ac"].state, "cool")
        self.assertFalse(c.owned)
        self.states["climate.ac"].state = "off"
        await c.async_tick()
        self.assertIsNone(c.interlock)
        self.assertEqual(self.states["climate.rad"].state, "heat")

    async def test_external_heat_stops_cooling_with_restart_delay(self):
        c = self.zone()
        c.ac_stopped -= 1000
        self.states["sensor.room"].state = "27"
        await c.async_set_mode("cool")
        self.assertEqual(c.owned, {"climate.ac"})
        self.change("climate.rad", adapter.state("heat", hvac_action="heating"))
        await asyncio.sleep(0)
        await c.async_tick()
        self.assertEqual(self.states["climate.ac"].state, "off")
        self.assertEqual(self.states["climate.rad"].state, "heat")
        self.states["climate.rad"].state = "off"
        await c.async_tick()
        self.assertIn("ac_entity: minimum off interval", c.issues)

    async def test_ac_conflict_stops_backup_floor(self):
        c = self.zone(floor_entity="climate.floor", floor_enabled=True, floor_delay_minutes=5,
                      heating_available_entity="binary_sensor.heat")
        self.states["binary_sensor.heat"] = adapter.state("off")
        floor = self.states["climate.floor"] = adapter.state("off", hvac_modes=["off", "heat"], temperature=25)
        with patch.object(co, "monotonic", return_value=0) as clock:
            await c.async_tick()
            clock.return_value = 300
            await c.async_tick()
            self.assertEqual(floor.state, "heat")
            self.states["climate.ac"].state = "cool"
            await c.async_tick()
            self.assertEqual(floor.state, "off")
            self.assertIsNone(c._floor_started_at)

    async def test_interlock_shutdown_retries_until_acknowledged(self):
        c = self.zone()
        await c.async_tick()
        self.states["climate.ac"].state = "cool"
        self.hass.services.async_call.side_effect = None
        await c.async_tick()
        self.assertIn("climate.rad", c.owned)
        self.assertTrue(c.interlock)
        self.states["climate.rad"].state = "off"
        await c.async_tick()
        self.assertNotIn("climate.rad", c.owned)

    async def test_override_suspended_and_restored_only_for_same_period(self):
        c = self.zone()
        await c.async_tick()
        await c.async_set_target(23.5)
        for period in ("unavailable", "unknown", "broken"):
            self.states["input_select.period"].state = period
            await c.async_tick()
            self.assertEqual(c.decision.status, "blocked")
            self.assertEqual(c.override, 23.5)
        saved = c._snapshot()
        c = self.zone()
        c.store.data = saved
        await c.async_restore()
        self.states["input_select.period"].state = "day"
        await c.async_tick()
        self.assertEqual(c.decision.target, 23.5)
        self.states["input_select.period"].state = "night"
        await c.async_tick()
        self.assertIsNone(c.override)
        self.assertEqual(c.decision.target, 20.5)

    async def test_one_hour_without_a_new_report_cannot_train_or_validate_forecasts(self):
        c = self.zone(outdoor_temperature_entity="sensor.out")
        self.states["sensor.room"].state = "22"
        outside = self.states["sensor.out"] = adapter.state("0", unit_of_measurement="°C")
        start = self.states["sensor.room"].last_reported
        with patch.object(co, "monotonic") as clock, patch.object(co.dt_util, "utcnow") as utc:
            for t in range(0, 3601, 30):
                clock.return_value = t
                utc.return_value = outside.last_reported = start + timedelta(seconds=t)
                await c.async_tick()
        self.assertFalse(c.engine.model.rates)
        self.assertNotEqual(c.forecast_status, "ready")
        self.assertEqual(c.quality.forecast_count, 0)
        self.assertLessEqual(c.daily.days[c.daily.today]["seconds"], 300)

    async def test_adaptive_wake_at_0640_in_local_time(self):
        c = self.zone(outdoor_temperature_entity="sensor.out", wake_time_entity="input_datetime.alarm",
                      morning_temperature=25)
        self.states["input_select.period"].state = "night"
        self.states["input_datetime.alarm"] = adapter.state("08:00:00")
        self.states["sensor.out"] = adapter.state("0", unit_of_measurement="°C")
        room = self.states["sensor.room"]
        room.state = "23"
        c.engine.model.rates["radiator"] = dict(rate=1.5, count=12, outdoor=0, mae=0.1)
        with patch.object(co.dt_util, "utcnow") as utc:
            for minute in (39, 40, 41):
                room.last_reported = utc.return_value = datetime(2026, 12, 1, 6, minute, tzinfo=timezone.utc)
                if minute == 41:
                    room.state = "23.5"
                await c.async_tick()
                self.assertEqual(c.decision.preheating, minute >= 40)
                self.assertEqual(c.decision.target, 25 if minute >= 40 else 20.5)
            self.states["input_datetime.alarm"].state = "unavailable"
            await c.async_tick()
            self.assertFalse(c.decision.preheating)
            self.assertEqual(self.states["climate.rad"].state, "off")

    async def test_bedtime_iso_and_invalid_alarm(self):
        c = self.zone(bedtime_entity="sensor.bed", outdoor_temperature_entity="sensor.out")
        self.states["input_select.period"].state = "evening"
        self.states["sensor.room"].state = "24"
        self.states["sensor.out"] = adapter.state("10", unit_of_measurement="°C")
        now = datetime.now(timezone.utc)
        self.states["sensor.bed"] = adapter.state((now + timedelta(minutes=45)).isoformat())
        with patch.object(co.dt_util, "utcnow", return_value=now):
            await c.async_tick()
            self.assertEqual(c.inputs.bedtime_minutes, 45)
            self.assertEqual(c.decision.recommendation, "open_before_sleep")
            self.states["sensor.bed"].state = "invalid"
            await c.async_tick()
            self.assertIsNone(c.inputs.bedtime_minutes)
            self.assertIn("bedtime_entity: expected time or ISO date and time", c.issues)

    async def test_speed_groups_use_reported_output(self):
        c = self.zone(radiator_fan_entity="fan.rad")
        fan = self.states["fan.rad"] = adapter.state("on", percentage=20)
        for speed, group in ((20, "low"), (35, "medium"), (80, "high")):
            fan.attributes["percentage"] = speed
            c.inputs = c._read()
            self.assertIn("|speed=" + group, c._thermal_regime())

    async def test_changed_adjustment_throttled_but_shutdown_immediate(self):
        c = self.zone(radiator_fan_entity="fan.rad", command_failure_threshold=1)
        fan = self.states["fan.rad"] = adapter.state("on", percentage=20)
        c.owned.add("fan.rad")
        with patch.object(co, "monotonic", return_value=100):
            self.hass.services.async_call.side_effect = adapter.FakeError("offline")
            await c._fan(50)
            self.hass.services.async_call.side_effect = self.apply_service
            await c._fan(70)
            self.assertEqual(self.hass.services.async_call.await_count, 1)
            await c._fan(0)
            self.assertEqual(fan.state, "off")

    async def test_flat_room_moves_whole_degree_valve_and_coarse_fan_up(self):
        c = self.zone(radiator_fan_entity="fan.rad", radiator_temperature_entity="sensor.surface")
        self.states["sensor.surface"] = adapter.state("40", unit_of_measurement="°C")
        rad = self.states["climate.rad"] = adapter.state(
            "heat", temperature=5, hvac_modes=["heat"], min_temp=5, max_temp=30, target_temp_step=1)
        fan = self.states["fan.rad"] = adapter.state("off", percentage=0, percentage_step=25)
        room = self.states["sensor.room"]
        room.state = "21.5"
        start = room.last_reported
        with patch.object(co, "monotonic") as clock, patch.object(co.dt_util, "utcnow") as utc:
            for t in range(0, 1231, 30):
                clock.return_value = t
                utc.return_value = room.last_reported = start + timedelta(seconds=t)
                await c.async_tick()
                if t == 0:
                    self.assertEqual((rad.attributes["temperature"], fan.attributes["percentage"]), (22, 25))
                if t == 630:
                    self.assertEqual((rad.attributes["temperature"], fan.attributes["percentage"]), (23, 50))
            self.assertEqual((rad.attributes["temperature"], fan.attributes["percentage"]), (23, 75))
            room.state = "21.8"
            await c.async_tick()
            self.assertEqual(fan.attributes["percentage"], 50)
            room.state = "21.9"
            await c.async_tick()
            self.assertEqual(fan.attributes["percentage"], 25)
            room.state = "22"
            await c.async_tick()
            self.assertEqual((rad.attributes["temperature"], fan.state), (5, "off"))

    async def test_health_and_late_report(self):
        c = self.zone(command_failure_threshold=2)
        rad = self.states["climate.rad"]
        for n, status in enumerate(("unstable", "lost")):
            c.commands.begin("climate.rad", "set_temperature", {"temperature": 25}, n,
                             report=rad.last_reported.timestamp())
            c.commands.failed("climate.rad", "set_temperature", n)
            c.commands.update_health(["climate.rad"], self.hass.states)
            self.assertEqual(c.commands.health["climate.rad"], status)
        self.assertIn("unavailable:climate.rad", c.notifications.conditions())
        rad.attributes["temperature"] = 25
        for offset, status in ((0, "lost"), (1, "recovering"), (2, "normal")):
            rad.last_reported += timedelta(seconds=offset)
            c.commands.update_health(["climate.rad"], self.hass.states)
            self.assertEqual(c.commands.health["climate.rad"], status)
        self.assertFalse(c.commands.issues())


class PolicyTests(unittest.TestCase):
    def fan(self, **config):
        engine = Engine(dict(radiator_entity="climate.rad", radiator_fan_entity="fan.rad", **config))
        data = Inputs(temperature=21.5, period="day", radiator_temperature=40, radiator_fan=True,
                      radiator_heating=True, temperature_reported=0, fan_speed=30)
        return engine, data

    def test_flat_or_falling_room_boosts_both_outputs_and_replays(self):
        for controller in ("hysteresis", "pi", "pid"):
            engine, data = self.fan(controller=controller)
            for now in range(0, 1201, 60):
                data.temperature_reported = now
                if now > 600:
                    data.temperature = 21.4
                d = verify_replay(self, engine, data, now)
                if now == 600:
                    self.assertGreaterEqual(d.fan_percent, 40)
                    self.assertAlmostEqual(d.radiator_boost, 0.5)
            self.assertGreaterEqual(d.fan_percent, 50)
            self.assertAlmostEqual(d.radiator_boost, 1)
            data.temperature = 21.9
            d = engine.evaluate(data, 1230)
            self.assertEqual(d.radiator_boost, 0)
            self.assertLess(d.fan_percent, 50)
            self.assertIsNone(engine.fan_ramp)

    def test_no_boost_on_cached_reports_or_unconfirmed_fan(self):
        engine, data = self.fan()
        for now in range(0, 1801, 60):
            if now > 600:
                data.temperature_reported = now
                data.radiator_fan = False
            d = engine.evaluate(data, now)
            self.assertEqual(d.radiator_boost, 0)
            self.assertEqual(d.fan_percent, 30)

    def test_slow_rise_steps_up_fast_rise_holds(self):
        for rise, expected in ((0.05, 35), (0.1, 30)):
            engine, data = self.fan()
            for now in range(0, 601, 60):
                data.temperature_reported = now
                data.temperature = 21.5 + rise * now / 600
                d = engine.evaluate(data, now)
            self.assertEqual(d.fan_percent, expected)
            self.assertEqual(d.radiator_boost, 0)

    def test_night_and_offset_caps_and_window_reset(self):
        engine, data = self.fan(night_temperature=22, night_fan_percent=32, pid_max_offset=0.5)
        data.period = "night"
        for now in range(0, 1801, 60):
            data.temperature_reported = now
            d = engine.evaluate(data, now)
            self.assertLessEqual(d.actuator_target, 22.5)
            self.assertLessEqual(d.fan_percent, 32)
        self.assertEqual((d.fan_percent, d.radiator_boost), (32, .5))
        data.window = True
        d = engine.evaluate(data, 1810)
        self.assertFalse(d.radiator)
        self.assertEqual(d.fan_percent, 0)

    def test_preheat_honors_override_alarm_and_cold_source(self):
        engine, data = self.fan(wake_time_entity="sensor.alarm", morning_temperature=23)
        data.period, data.warmup_minutes, data.wake_minutes, data.wake_at = "night", 90, 75, 10000
        d = verify_replay(self, engine, data, 0)
        self.assertTrue(d.preheating)
        self.assertEqual(d.fan_percent, 30)
        data.warmup_minutes = 45
        self.assertTrue(verify_replay(self, engine, data, 30).preheating)
        data.wake_at = 11000
        self.assertFalse(engine.evaluate(data, 40).preheating)
        data.warmup_minutes = 90
        self.assertFalse(engine.evaluate(data, 60, override=21).preheating)
        self.assertFalse(engine.evaluate(data, 70, mode="cool").preheating)
        data.heating_available = False
        self.assertFalse(engine.evaluate(data, 80).preheating)
        data.heating_available = True
        data.window = True
        self.assertFalse(engine.evaluate(data, 90).preheating)

    def test_warming_estimate_excludes_airing_noise_and_incompatible_weather(self):
        model = ThermalModel()
        good = dict(count=12, outdoor=0, rate=1.5, mae=0.1)
        model.rates = {"radiator|w=True": good, "radiator+floor": good, "radiator_fan|speed=high": good,
                       "radiator|cook=True": good, "radiator": good | {"outdoor": 10}}
        data = Inputs(temperature=20, outdoor_temperature=0)
        self.assertIsNone(model.warmup_minutes(data, DEFAULTS))
        model.rates["radiator"] = good
        self.assertEqual(model.warmup_minutes(data, DEFAULTS), 80)

    def test_distinct_unchanged_reports_train_and_regime_change_resets(self):
        model = ThermalModel()
        for t in range(0, 3601, 30):
            model.observe(20, 0, "idle", t, reported=t // 300 * 300)
        self.assertEqual(model.rates["idle"]["count"], 12)
        model.observe(20, 0, "radiator", 3610, reported=3600)
        model.observe(20, 0, "idle", 3620, reported=3600)
        model.observe(20, 0, "idle", 3900, reported=3900)
        self.assertEqual(model.rates["idle"]["count"], 12)

    def test_edge_oscillation_does_not_cycle_hood_or_block_co2(self):
        engine = Engine(dict(kitchen_control_enabled=True, shower_control_enabled=True))
        data = Inputs(window=True, period="day", outdoor_temperature=5)
        values = []
        for t, temp in enumerate((22.3, 22.2, 22.3, 22.2, 22.3, 22.5)):
            data.temperature = temp
            d = verify_replay(self, engine, data, t * 30, 23)
            values.append(d.kitchen_airflow_percent)
            self.assertEqual(bool(d.kitchen_airflow_percent), d.shower_requested)
        self.assertEqual(values, [20, 0, 0, 0, 0, 20])
        data.temperature, data.co2 = 22.2, 1300
        self.assertEqual(engine.evaluate(data, 180).kitchen_airflow_percent, 20)
        data.temperature = 21
        self.assertEqual(engine.evaluate(data, 210).kitchen_airflow_percent, 0)

    def test_ventilation_trends_efficiency_and_early_warning(self):
        trends, engine = VentilationTrends(), Engine({})
        data = Inputs(window=True, period="day", outdoor_temperature=5, cooking=False,
                      kitchen_airflow=50, shower_airflow=0)
        for t in range(0, 181, 60):
            data.temperature_reported = t
            data.temperature, data.co2 = 22.5 - t / 600, 1250 - t
            trends.observe(data, t, t, None, DEFAULTS)
            d = verify_replay(self, engine, data, t)
        self.assertEqual(d.co2_minutes, 5)
        self.assertEqual(d.temperature_minutes, 2)
        self.assertEqual(d.airing_minutes, 5)
        self.assertEqual(d.recommendation, "close_soon_air_quality_unresolved")
        self.assertEqual(trends.efficiency["kitchen_50_shower_0"]["drop_ppm_min"], 60)
        data.co2 = 700
        self.assertEqual(engine.evaluate(data, 190).recommendation, "close_window")
        data.kitchen_airflow = 0
        trends.observe(data, 210, 210, None, DEFAULTS)
        self.assertIsNone(data.co2_rate)

    def test_humidity_early_start_requires_distinct_samples(self):
        trends = VentilationTrends()
        engine = Engine({"shower_control_enabled": True})
        data = Inputs(period="day", temperature=22)
        for t, humidity in ((0, 50), (30, 53), (60, 56)):
            data.shower_humidity = humidity
            trends.observe(data, t, None, t, DEFAULTS)
            self.assertEqual(engine.evaluate(data, t).shower_requested, t == 60)
        trends.observe(data, 400, None, 60, DEFAULTS)
        self.assertFalse(engine.evaluate(data, 400).shower_requested)

    def test_daily_metrics_rollover_restore_and_repeated_advice(self):
        reports, quality, commands = DailyReports(), QualityMetrics(), CommandMonitor()
        t0 = datetime(2026, 12, 1, 22, 59, 30, tzinfo=timezone.utc)
        data = Inputs(temperature=21, floor_heating=True)
        for t in range(0, 180 * 60, 60):
            quality.forecast_count += 1
            quality.forecast_error += 0.25
            if t == 0:
                commands.begin("switch.one", "turn_on", {}, t)
                commands.failed("switch.one", "turn_on", t)
            if t >= 150 * 60:
                data.temperature = 22
            reports.observe(t, t0 + timedelta(seconds=t), data, 22, .3, True, quality, commands)
        day = reports.report()["days"]["2026-12-01"]
        self.assertEqual(day["underheat_minutes"], 60.5)
        self.assertEqual(day["mae_c"], 1)
        self.assertEqual(day["forecast_mae_c"], 0.25)
        self.assertEqual(day["failed_commands"], 1)
        self.assertEqual(day["floor_heating_minutes"], 60.5)
        restored = DailyReports()
        restored.restore(json.loads(json.dumps(reports.snapshot())))
        restored.observe(0, t0 + timedelta(days=2), data, 22, .3, True, QualityMetrics(), CommandMonitor())
        self.assertEqual(restored.report()["days"]["2026-12-01"], day)
        self.assertIn("недогрев", restored.report()["recommendations"][0])

    def test_daily_excludes_gaps_and_blocked_periods(self):
        reports = DailyReports()
        for t, active in ((0, True), (60, True), (90, False), (120, True), (300, True)):
            reports.observe(t, datetime.now(timezone.utc), Inputs(temperature=22.3), 22, .3,
                            active, QualityMetrics(), CommandMonitor())
        row = reports.report()["days"][reports.today]
        self.assertEqual((row["observed_minutes"], row["in_band_percent"]), (1, 100))

    def test_opt_in_kp_change_is_reversible_bounded_and_needs_two_clean_days(self):
        reports = DailyReports()
        cfg = DEFAULTS | {"controller": "pi", "adaptive_kp": True}
        day = datetime(2026, 12, 3).date()
        row = dict(seconds=15000, over=100, confirmed_deficit=4000, failures=0)
        reports.days["2026-12-01"] = row
        self.assertEqual(reports.heating_kp(day, cfg), .5)
        reports.days["2026-12-02"] = row.copy()
        for _ in range(10):
            self.assertEqual(reports.heating_kp(day, cfg), .525)
        self.assertEqual(cfg["pid_kp"], .5)
        self.assertEqual(reports.heating_kp(day, cfg | {"adaptive_kp": False}), .5)
        self.assertEqual(reports.heating_kp(day, cfg | {"pid_kp": 4.9}), 5)
        reports.days["2026-12-02"]["failures"] = 1
        self.assertEqual(reports.heating_kp(day, cfg), .5)
