"""State acquisition, serialized decisions and conservative HA actuation."""

import asyncio
from bisect import bisect_left
from dataclasses import asdict
from datetime import datetime, timedelta, time as wall_time
import logging
from math import ceil, floor, isfinite
from time import monotonic, perf_counter, time

from homeassistant.core import callback, Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import ACTUATOR_FIELDS, DEFAULTS, DOMAIN, SENSOR_FIELDS, EXHAUST_FIELDS, INFLUENCE_DEFAULTS, entity_ids
from .adaptive import ResidualHeat
from .engine import Engine, Inputs
from .ventilation import speed_curve, interpolate, supported_percentage
from .notifications import ComfortNotifications
from .debug_recorder import DebugRecorder, state_snapshot
from .monitoring import CommandMonitor, QualityMetrics, Timings, number
from .replay import checkpoint
from .trends import VentilationTrends
from .daily import DailyReports

_LOGGER = logging.getLogger(__name__)
WEATHER_TIMEOUT_SECONDS = 30


class ComfortCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.entry = entry
        # Options are a complete snapshot: omitted optional roles mean removal.
        self.config = DEFAULTS | dict(entry.options or entry.data)
        self.debug = DebugRecorder(hass, entry.entry_id, self.config)
        self.commands = CommandMonitor(self.config["command_confirmation_seconds"],
                                       self.config["command_failure_threshold"])
        self.quality = QualityMetrics()
        self.daily = DailyReports()
        self.engine = Engine(self.config)
        self.residual = ResidualHeat()
        self.ventilation = VentilationTrends()
        self.timings = Timings()
        self._stop_times = {}
        self._event_at = None
        self._requested_at = None
        self._pending_starts = {}
        self._floor_started_at = None
        self._saved_key = None
        self._saved_quality = 0
        self._quality_saved_at = monotonic()
        self._store_lock = asyncio.Lock()
        self._revision = 0
        self._applying = None
        self._stopping = False
        self._off_requests = 0
        self._service_deadlines = set()
        self._bindings = {}
        self._weather_cache = None
        self.mode = "heat"
        self.override = None
        self.override_period = None
        self.inputs = Inputs()
        self.decision = None
        self.lock = asyncio.Lock()
        self._tick_queued = False
        self.prepared_platforms = set()
        self.owned = set()
        self.last_commands = {}
        self.failed_commands = {}
        self.ac_stopped = monotonic()  # Restart never bypasses compressor cooldown.
        self.issues = []
        self.regime_reason = "operating_state_unknown"
        self.radiator_command = {}
        self._standby_report = None
        self.radiator_heat_state = None
        self.notifications = ComfortNotifications(self)
        self.manual_hold = False
        self.interlock = None
        self.active = False
        self.exhaust_holds = set()
        self.exhaust_expected = {}
        self.exhaust_duty_since = {}
        self.exhaust_contexts = []
        self.weather_rows = []
        self.weather_updated = None
        self.weather_error = None
        self._weather_task = None
        self.estimate_status = None
        self.store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")

    async def async_restore(self):
        """Restore persisted state without sending commands during entry setup."""
        self.debug.record("session_start", config={k: v for k, v in self.config.items()
                          if k not in ("name", "notification_service")})
        saved = await self.store.async_load() or {}
        self.notifications.restore(saved.get("notifications", {}))
        if saved.get("model_sources") == self._model_sources():
            self.engine.model.restore(saved.get("thermal_model"))
            self.residual.restore(saved.get("residual_rises"))
            self.quality.restore_controllers(saved.get("controllers"))
            self.daily.restore(saved.get("daily"))
            if saved.get("kp_basis") != self._kp_basis():
                for row in self.daily.days.values():
                    row["confirmed_deficit"] = 0
        self.mode = saved.get("mode", "heat")
        if self.mode not in ("off", "heat", "cool"):
            self.mode = "off"
        self.override = saved.get("override")
        self.override_period = saved.get("override_period")
        # Restore climate ownership; exhaust commands while offline cannot be attributed.
        configured = set(self._ids((*ACTUATOR_FIELDS, *EXHAUST_FIELDS)))
        exhaust_entities = {self.config.get(k) for k in EXHAUST_FIELDS}
        self.owned = (set(saved.get("owned", [])) & configured) - exhaust_entities
        self._pending_starts = {e: stamp for e, stamp in saved.get("pending_starts", {}).items()
                                if e in self.owned and isinstance(stamp, (int, float))}
        self.exhaust_holds = set(saved.get("exhaust_holds", [])) & configured
        self.exhaust_expected = {k: tuple(v) for k, v in saved.get("exhaust_expected", {}).items() if k in self.owned}
        self.manual_hold = bool(saved.get("manual_hold", False))
        self.engine.floor_locked = bool(saved.get("floor_locked", False))
        if saved.get("floor_started_at") is not None:
            self._floor_started_at = saved["floor_started_at"]
            self.engine.floor_since = monotonic() - max(0, time() - self._floor_started_at)
            self.engine.deficit_since = monotonic() - self.config["floor_delay_minutes"] * 60

        self._saved_key = self._storage_key()

    def _snapshot(self):
        return {
            "model_sources": self._model_sources(),
            "notifications": self.notifications.snapshot(),
            "thermal_model": {key: dict(value) for key, value in self.engine.model.rates.items()},
            "mode": self.mode, "override": self.override,
            "override_period": self.override_period, "owned": sorted(self.owned),
            "manual_hold": self.manual_hold, "floor_locked": self.engine.floor_locked,
            "exhaust_holds": sorted(self.exhaust_holds),
            "exhaust_expected": dict(self.exhaust_expected),
            "floor_started_at": self._floor_started_at,
            "pending_starts": dict(self._pending_starts),
            "controllers": {k: dict(v) for k, v in self.quality.controllers.items()},
            "daily": self.daily.snapshot(),
            "kp_basis": self._kp_basis(),
            "residual_rises": list(self.residual.rises),
        }

    def _kp_basis(self):
        return {key: self.config[key] for key in ("controller", "pid_kp", "pid_ki", "pid_kd",
                                                 "pid_max_offset", "deadband", "adaptive_kp")}

    def _model_sources(self):
        """Changing sensors/appliances invalidates coefficients from the old room setup."""
        return {key: self.config.get(key) for key in (
            *(k for k in SENSOR_FIELDS if k not in ("wake_time_entity", "bedtime_entity")),
            *ACTUATOR_FIELDS, "kitchen_speed_curve",
            *INFLUENCE_DEFAULTS, "radiator_hot_delta", "radiator_cold_delta")}

    def _storage_key(self):
        # The model can have hundreds of rows. Compare its revision, not a deep copy.
        return (self.mode, self.override, self.override_period, self.manual_hold,
                self.engine.floor_locked, self._floor_started_at, frozenset(self.owned),
                frozenset(self.exhaust_holds), tuple(self.exhaust_expected.items()),
                tuple(self._pending_starts.items()), self.engine.model.revision,
                tuple(self.notifications.sent.items()), tuple(self.residual.rises))

    def _mark_saved(self, key, revision):
        self._saved_key = key
        self._saved_quality = revision
        self._quality_saved_at = monotonic()

    def _save(self):
        key = self._storage_key()
        revision = (self.quality.controller_revision, self.daily.revision)
        if (key == self._saved_key and (self._saved_quality == revision
                                      or monotonic() - self._quality_saved_at < 900)):
            return
        self.store.async_delay_save(self._snapshot, 1)
        self._mark_saved(key, revision)

    def _ids(self, fields):
        # Bindings are immutable between start and options-triggered reload.
        fields = tuple(fields)
        if fields in self._bindings:
            return self._bindings[fields]
        return tuple(entity_ids(self.config, fields))

    @callback
    def start(self):
        for fields in (ACTUATOR_FIELDS, EXHAUST_FIELDS, ("radiator_fan_entity",),
                       (*ACTUATOR_FIELDS, *EXHAUST_FIELDS), (*SENSOR_FIELDS, *ACTUATOR_FIELDS)):
            self._bindings[tuple(fields)] = tuple(dict.fromkeys(entity_ids(self.config, fields)))
        watched = self._ids((*SENSOR_FIELDS, *ACTUATOR_FIELDS))
        self.entry.async_on_unload(async_track_state_change_event(self.hass, watched, self._changed))
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._request_tick, timedelta(seconds=30)))
        self.active = True
        self._request_tick()

    @callback
    def _request_tick(self, _now=None):
        if self._tick_queued or not self.active:
            return
        self._tick_queued = True
        self._requested_at = perf_counter()
        self.hass.async_create_task(self.async_tick(queued=True), eager_start=False)

    def _invalidate(self, *, urgent=False):
        self._revision += 1
        if urgent:
            # Expire only energizing service awaits. Shutdown must run to completion.
            for deadline in tuple(self._service_deadlines):
                if not deadline.expired():
                    deadline.reschedule(asyncio.get_running_loop().time())

    def _outdated(self):
        return (self._stopping or self._off_requests or
                (self._applying is not None and self._applying != self._revision))

    @callback
    def _changed(self, event):
        if not self.active:
            return
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        entity = event.data["entity_id"]
        if entity in (self.config.get("window_entity"), self.config.get("temperature_entity"),
                      self.config.get("period_entity"), self.config.get("heating_available_entity"),
                      self.config.get("wake_time_entity")):
            unsafe = (not new or new.state in ("unknown", "unavailable")
                      or (entity == self.config.get("window_entity") and new.state == "on"))
            self._invalidate(urgent=unsafe)
        if self.decision and (
            (entity == self.config.get("ac_entity") and (self.decision.radiator or self.decision.floor)
             and (not new or new.state != "off"))
            or (self.decision.cooling and entity in (self.config.get("radiator_entity"),
                                                    self.config.get("floor_entity"),
                                                    self.config.get("radiator_temperature_entity")))
        ):
            self._invalidate(urgent=True)
        if entity in self._ids((*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
            if entity not in self.quality.device_states:
                self.quality.device(entity, old)
            self.quality.device(entity, new)
        if self.debug.enabled:
            self.debug.record("state_changed", entity_id=entity,
                              old=state_snapshot(old), new=state_snapshot(new))
        if (new and entity in self._ids(EXHAUST_FIELDS)
                and (new.context.id in self.exhaust_contexts or new.context.parent_id in self.exhaust_contexts)
                and entity in self.owned):
            self.exhaust_expected[entity] = self._exhaust_signature(new)
        if (new and old and entity in self._ids(EXHAUST_FIELDS)
                and (self._exhaust_signature(new) != self._exhaust_signature(old)
                     or new.context.id != old.context.id)
                and new.state in ("on", "off")
                and new.context.id not in self.exhaust_contexts
                and new.context.parent_id not in self.exhaust_contexts):
            self._forget_device(entity)
            if new.state == "on":
                self.exhaust_holds.add(entity)
            else:
                self.exhaust_holds.discard(entity)
            self.exhaust_expected.pop(entity, None)
            self.exhaust_duty_since.pop(entity, None)
            self._save()
        if (new and old and event.data["entity_id"] == self.config.get("ac_entity")
                and new.state == "off" and old.state != "off"):
            self.ac_stopped = monotonic()
        # User-originated physical edits suspend automatic management until resume.
        if (new and entity in self._ids(ACTUATOR_FIELDS)
                and entity not in self._ids(("radiator_fan_entity",))
                and new.context.user_id is not None and new.context.parent_id is None):
            self.manual_hold = True
            self._invalidate(urgent=True)
            self._forget_device(entity)
            self._save()
        # Fan changes never suspend the controller. A changed output invalidates
        # the successful-command throttle so the next cycle can restore it.
        if entity in self._ids(("radiator_fan_entity",)) and new:
            last = self.last_commands.get(entity, (None, 0))[0]
            if last:
                matches = (new.state == "off" if last == ("off",) else
                           new.state == "on" and (last == ("on",) or
                           self.commands.matches("set_percentage", {"percentage": last[1]}, new)))
                if not matches:
                    self.last_commands.pop(entity, None)
        self._check_commands()
        self._request_tick()

    def _forget_device(self, entity, *, keep_failure=False):
        self.commands.cancel(entity)
        self.owned.discard(entity)
        self._pending_starts.pop(entity, None)
        self._stop_times.pop(entity, None)
        self.last_commands.pop(entity, None)
        if not keep_failure:
            self.failed_commands.pop(entity, None)
        if entity == self.config.get("radiator_entity"):
            self._standby_report = None
        if entity == self.config.get("floor_entity"):
            self._floor_started_at = None
            self.engine.floor_since = None

    @staticmethod
    def _exhaust_signature(state):
        return (state.state, state.attributes.get("percentage"), state.attributes.get("brightness"))

    def _check_exhaust_overrides(self):
        # Compare actual output, including edits made by automations without user_id.
        for key in EXHAUST_FIELDS:
            entity = self.config.get(key)
            state = self.hass.states.get(entity) if entity else None
            expected = self.exhaust_expected.get(entity)
            if state and state.state in ("on", "off") and expected:
                if self._exhaust_signature(state) != expected:
                    self._forget_device(entity)
                    if state.state == "on":
                        self.exhaust_holds.add(entity)
                    else:
                        self.exhaust_holds.discard(entity)
                    self.exhaust_expected.pop(entity, None)

    @callback
    def _request_weather(self):
        entity = self.config.get("weather_entity")
        if not entity:
            return
        state = self.hass.states.get(entity)
        if state is None or state.state in ("unknown", "unavailable"):
            # HA may load this integration before the weather platform.
            self.weather_rows = []
            self._weather_cache = None
            self.weather_updated = None
            self.weather_error = None
            if self._weather_task is not None and not self._weather_task.done():
                self._weather_task.cancel()
            return
        if self._weather_task is not None and not self._weather_task.done():
            return
        interval = 60 if self.weather_error else 1800
        if self.weather_updated is not None and monotonic() - self.weather_updated < interval:
            return
        self._weather_task = self.entry.async_create_background_task(
            self.hass, self._fetch_weather(entity), "Apartment Comfort hourly forecast", eager_start=False)

    async def _fetch_weather(self, entity):
        try:
            async with asyncio.timeout(WEATHER_TIMEOUT_SECONDS):
                response = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": entity, "type": "hourly"},
                    blocking=True, return_response=True)
            forecast = response[entity]["forecast"]
            if not isinstance(forecast, list):
                raise ValueError("invalid hourly forecast")
            error = None
        except Exception as err:
            # Providers can surface their own transport exceptions. Apply the same retry interval.
            forecast = []
            error = str(err) or type(err).__name__
            self.debug.record("weather_error", error_type=type(err).__name__, error=error)
        if self.active and not asyncio.current_task().cancelling():
            self.weather_rows = forecast
            self._weather_cache = None
            self.weather_error = error
            self.weather_updated = monotonic()
            self._request_tick()

    def _weather_inputs(self, data):
        weather = self._state("weather_entity", fresh=True)
        if weather is None:
            return
        data.weather_condition = weather.state
        attrs = weather.attributes
        unit = attrs.get("temperature_unit", "°C")
        def number(value, temperature=False):
            try:
                value = float(value)
                if temperature:
                    value = TemperatureConverter.convert(value, unit, "°C")
                return value if isfinite(value) and (-60 <= value <= 60 if temperature else 0 <= value <= 100) else None
            except (HomeAssistantError, TypeError, ValueError):
                return None
        current = number(attrs.get("temperature"), True)
        if data.outdoor_temperature is None:
            data.outdoor_temperature = current
        if data.outdoor_humidity is None:
            data.outdoor_humidity = number(attrs.get("humidity"))
        if current is None:
            return
        # Rebuild once per response or provider unit change. The interpolation
        # horizon still moves with the clock between forecast updates.
        cache = self._weather_cache
        if cache is None or cache[0] is not self.weather_rows or cache[1] != unit:
            points = {}
            for row in self.weather_rows:
                if not isinstance(row, dict) or not isinstance(row.get("datetime"), str):
                    continue
                try:
                    stamp = datetime.fromisoformat(row["datetime"].replace("Z", "+00:00"))
                    temp = number(row.get("temperature"), True)
                    if stamp.tzinfo is not None and temp is not None:
                        points[stamp.timestamp()] = temp
                except (ValueError, TypeError, OSError, OverflowError):
                    continue
            cache = self._weather_cache = (self.weather_rows, unit, sorted(points), points)
        stamps, points = cache[2:]
        now = dt_util.utcnow().timestamp()
        horizon = now + self.config["forecast_minutes"] * 60
        index = bisect_left(stamps, horizon)
        if index == len(stamps) or stamps[index] > now + 10800:
            return
        t1 = stamps[index]
        t0 = stamps[index - 1] if index and stamps[index - 1] > now else now
        v0 = points[t0] if t0 > now else current
        data.weather_temperature_delta = v0 + (points[t1] - v0) * (horizon - t0) / (t1 - t0) - current

    def _state(self, key, *, fresh=False, entity_id=None):
        entity_id = entity_id or self.config.get(key)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            self.issues.append(f"{key}: unavailable")
            return None
        if fresh:
            if (dt_util.utcnow() - state.last_reported).total_seconds() > self.config["stale_minutes"] * 60:
                self.issues.append(f"{key}: stale")
                return None
        return state

    def _number(self, key, kind=None):
        state = self._state(key, fresh=True)
        if state is None:
            return None
        try:
            value = float(state.state)
            unit = state.attributes.get("unit_of_measurement")
            if kind == "temperature":
                value = TemperatureConverter.convert(value, unit, "°C")
                if not -60 <= value <= 120:
                    raise ValueError("temperature outside plausible range")
            elif kind == "humidity" and (unit != "%" or not 0 <= value <= 100):
                raise ValueError("humidity must be 0..100 percent")
            elif kind == "co2" and (unit != "ppm" or value < 0):
                raise ValueError("CO2 must be in ppm")
            elif kind == "power":
                if unit == "kW":
                    value *= 1000
                elif unit != "W":
                    raise ValueError("power must be W or kW")
                if value < 0:
                    raise ValueError("negative power")
            if not isfinite(value):
                raise ValueError("non-finite")
            return value
        except (ValueError, TypeError, HomeAssistantError):
            self.issues.append(f"{key}: invalid value or unit")
            return None

    def _bool(self, key, missing=None):
        if not self.config.get(key):
            return missing
        state = self._state(key)
        if state is None:
            return None
        if state.state in ("on", "off"):
            return state.state == "on"
        self.issues.append(f"{key}: expected on/off")
        return None

    def _confirmed_action(self, key, action):
        state = self._state(key)
        if state is None:
            return None
        actual = state.attributes.get("hvac_action")
        if state.state == "off" or actual in ("idle", "off"):
            return False
        if actual == action and self._state(key, fresh=True) is not None:
            return True
        return None

    def _local_now(self):
        now = dt_util.utcnow()
        return dt_util.as_local(now) if hasattr(dt_util, "as_local") else now

    def _next_time(self, key, now):
        state = self._state(key)
        if state is None:
            return None
        try:
            value = state.state.strip()
            if ":" not in value:
                raise ValueError
            if len(value) <= 8:
                when = datetime.combine(now.date(), wall_time.fromisoformat(value), now.tzinfo)
                if when <= now:
                    when += timedelta(days=1)
            else:
                when = datetime.fromisoformat(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=now.tzinfo)
            seconds = when.timestamp() - now.timestamp()
            if seconds > 0:
                return when.timestamp(), seconds / 60
        except (ValueError, OverflowError, OSError):
            self.issues.append(f"{key}: expected time or ISO date and time")
        return None

    def _schedule(self, now):
        data, cfg = self.inputs, self.config
        if data.temperature is None:
            return
        if data.period in (cfg["night_state"], cfg["pre_wake_state"]):
            alarm = self._next_time("wake_time_entity", now)
            if alarm:
                data.wake_at, data.wake_minutes = alarm
                data.wake_minutes = ceil(data.wake_minutes)
                data.warmup_minutes = self.engine.model.warmup_minutes(data, cfg)
        if data.period in (cfg["evening_state"], cfg["pre_sleep_state"]):
            bedtime = self._next_time("bedtime_entity", now)
            if bedtime and bedtime[1] <= 180:
                data.bedtime_minutes = ceil(bedtime[1])
            elif not cfg.get("bedtime_entity") and data.period == cfg["pre_sleep_state"]:
                remaining = cfg["night_ramp_minutes"] - (data.pre_sleep_minutes or 0)
                data.bedtime_minutes = ceil(remaining) if remaining > 0 else cfg["forecast_minutes"]
            if data.bedtime_minutes:
                data.bedtime_forecast, _ = self.engine.model.estimate(data, data.bedtime_minutes, cfg)

    def _read(self):
        period = self._state("period_entity")
        data = Inputs(
            temperature=self._number("temperature_entity", "temperature"),
            period=period.state if period else None,
            window=self._bool("window_entity", False),
            heating_available=self._bool("heating_available_entity", True),
            presence=self._bool("presence_entity"),
            outdoor_temperature=self._number("outdoor_temperature_entity", "temperature"),
            pipe_temperature=self._number("pipe_temperature_entity", "temperature"),
            radiator_temperature=self._number("radiator_temperature_entity", "temperature"),
            floor_heating=self._confirmed_action("floor_entity", "heating"),
            ac_cooling=self._confirmed_action("ac_entity", "cooling"),
            radiator_fan=self._radiator_fan_state(),
            room_humidity=self._number("room_humidity_entity", "humidity"),
            shower_humidity=self._number("shower_humidity_entity", "humidity"),
            outdoor_humidity=self._number("outdoor_humidity_entity", "humidity"),
            co2=self._number("co2_entity", "co2"), cooking=self._bool("cooking_entity"),
            computer_power=self._number("computer_power_entity", "power"),
            shower_exhaust=self._bool("shower_exhaust_entity"),
            kitchen_exhaust=self._bool("kitchen_exhaust_entity"),
            shower_airflow=self._exhaust_airflow("shower_exhaust_entity"),
            kitchen_airflow=self._exhaust_airflow("kitchen_exhaust_entity"),
        )
        if data.temperature is not None:
            room = self.hass.states.get(self.config["temperature_entity"])
            data.temperature_reported = room.last_reported.timestamp()
            data.temperature_report_age = int((dt_util.utcnow() - room.last_reported).total_seconds())
        if (period and period.state == self.config["pre_sleep_state"]
                and self.config["night_ramp_minutes"]):
            data.pre_sleep_minutes = (dt_util.utcnow() - period.last_changed).total_seconds() / 60
        data.radiator_heating = self._radiator_heating(data)
        if data.radiator_fan:
            speeds = []
            for entity in self._ids(("radiator_fan_entity",)):
                fan = self.hass.states.get(entity)
                if fan.state == "on" and entity.startswith("fan."):
                    speed = fan.attributes.get("percentage")
                    if number(speed) and 0 < speed <= 100:
                        speeds.append(speed)
            if speeds:
                data.fan_speed = round(sum(speeds) / len(speeds), 1)
        self._weather_inputs(data)
        def stamp(key):
            entity = self.config.get(key)
            state = self.hass.states.get(entity) if entity else None
            return state.last_reported.timestamp() if state else None

        self.ventilation.observe(data, dt_util.utcnow().timestamp(), stamp("co2_entity"),
                                 stamp("shower_humidity_entity"), self.config)
        return data

    def _exhaust_airflow(self, key):
        entity = self.config.get(key)
        exhaust = self.hass.states.get(entity) if entity else None
        if exhaust is None or exhaust.state not in ("on", "off"):
            return None
        if exhaust.state == "off":
            return 0
        try:
            command = exhaust.attributes.get("percentage")
            if exhaust.attributes.get("brightness") is not None:
                command = float(exhaust.attributes["brightness"]) * 100 / 255
            if command is None:
                return 100
            command = float(command)
            if not isfinite(command):
                return None
            if key == "kitchen_exhaust_entity":
                return interpolate(command, speed_curve(self.config["kitchen_speed_curve"]))
            return max(0, min(100, command))
        except (TypeError, ValueError):
            return None

    @property
    def radiator_heat_source(self):
        return "surface" if self.config.get("radiator_temperature_entity") else "hvac_action"

    def _radiator_heating(self, data):
        """Estimate heat output, including residual heat after the valve closes."""
        if self.radiator_heat_source == "hvac_action":
            return self._confirmed_action("radiator_entity", "heating")
        if data.radiator_temperature is None or data.temperature is None:
            self.radiator_heat_state = None
        else:
            delta = data.radiator_temperature - data.temperature
            if delta >= self.config["radiator_hot_delta"]:
                self.radiator_heat_state = True
            elif delta <= self.config["radiator_cold_delta"]:
                self.radiator_heat_state = False
        return self.radiator_heat_state

    async def async_tick(self, _now=None, *, queued=False):
        try:
            await self._async_tick(queued)
        except Exception as err:
            self.debug.record("cycle_error", error_type=type(err).__name__, error=str(err))
            raise

    async def _async_tick(self, queued):
        requested = self._requested_at if queued else None
        started = perf_counter()
        async with self.lock:
            self.timings.add("lock", perf_counter() - started)
            self._event_at = requested or started
            self._applying = self._revision
            try:
                await self._run_cycle(queued)
            finally:
                self._applying = None
                self._event_at = None
                self.timings.add("cycle", perf_counter() - started)

    async def _run_cycle(self, queued):
        compute_started = perf_counter()
        if queued:
            # Events during service I/O can request one pass over the newest states.
            self._tick_queued = False
        if not self.active:
            return
        self.issues = []
        self.interlock = None
        self._check_commands()
        self.radiator_command = {}
        self._check_exhaust_overrides()
        self._request_weather()
        if self.weather_error:
            self.issues.append(f"weather forecast: {self.weather_error}")
        self.inputs = self._read()
        for entity in self._ids((*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
            self.quality.device(entity, self.hass.states.get(entity))
        now = monotonic()
        self.engine.model.observe(
            self.inputs.temperature, self.inputs.outdoor_temperature,
            self._thermal_regime(), now, self.config["learning_enabled"],
            reported=self.inputs.temperature_reported, age=self.inputs.temperature_report_age)
        local_now = self._local_now()
        self._schedule(local_now)
        known_period = self.engine.target(self.inputs.period, None) is not None
        if known_period and self.override is not None:
            if self.engine.target(self.override_period, None) is None:
                self.override_period = self.inputs.period
            elif self.inputs.period != self.override_period:
                self.override = self.override_period = None
        effective_override = self.override if known_period else None
        tuning = (self.config["adaptive_kp"] and self.config["controller"] in ("pi", "pid")
                  and self.mode == "heat" and effective_override is None and self.inputs.window is False
                  and self.inputs.heating_available is True and not self.manual_hold
                  and self.config["control_enabled"] and self.config["learning_enabled"]
                  and self.config.get("radiator_entity") is not None)
        self.engine.config["pid_kp"] = (self.daily.heating_kp(local_now.date(), self.config)
                                        if tuning else self.config["pid_kp"])
        if self.manual_hold or not self.config["control_enabled"]:
            self.engine.pid.reset()
            self.engine.fan_ramp = self.engine.fan_taper = None
            self.engine.coast_until = self.engine.coast_target = None
        predicted, self.estimate_status = self.engine.model.estimate(
            self.inputs, self.config["forecast_minutes"], self.config)
        self.residual.observe(self.inputs, now, self.config["learning_enabled"]
                              and self.config["control_enabled"] and not self.manual_hold
                              and self.config.get("radiator_entity") not in self.owned)
        self.inputs.forecast_ready = self.estimate_status == "ready"
        if self.config.get("radiator_entity") in self.owned and not self.manual_hold:
            self.inputs.residual_rise = self.residual.credit
        if self._floor_started_at is not None and self.engine.floor_since is None:
            self.engine.floor_since = now - max(0, time() - self._floor_started_at)
        replay = checkpoint(self.engine, now, predicted) if self.debug.enabled else None
        self.decision = self.engine.evaluate(
            self.inputs, now, self.mode, effective_override, predicted_temperature=predicted)
        self.timings.add("compute", perf_counter() - compute_started)
        if self.config["control_enabled"] and not self.manual_hold:
            protect_room = self.decision.airing_stage in ("limited", "paused")
            if protect_room:
                await self._apply_exhaust()
            climate_ok = await self._apply()
            if not climate_ok:
                self.engine.pid.reset()
            if not protect_room:
                await self._apply_exhaust()
        elif not self.config["control_enabled"]:
            self.exhaust_duty_since.clear()
            if self.owned:
                await self._release_all()
        elif self.manual_hold:
            # A manual climate pause must not leave externally started
            # radiator fans heating the room without a managed heat request.
            for key in ("floor_entity", "radiator_entity", "ac_entity"):
                entity = self.config.get(key)
                if entity in self.owned:
                    await self._off(entity)
            await self._fan(0)
            exhaust_to_stop = set(self.exhaust_duty_since)
            if self.decision.airing_stage != "normal":
                exhaust_to_stop.update(self.owned.intersection(self._ids(EXHAUST_FIELDS)))
            for entity in exhaust_to_stop:
                if await self._off(entity):
                    self.exhaust_duty_since.pop(entity, None)
        # A rejected request cannot consume the floor's runtime allowance.
        # Ownership starts before the first service call, so ambiguous or
        # partially successful starts still count towards the safety limit.
        if self.decision.floor and self.config["floor_entity"] not in self.owned:
            self.engine.floor_since = None
        self._check_commands()
        self.commands.update_health(self._ids((*ACTUATOR_FIELDS, *EXHAUST_FIELDS)), self.hass.states)
        self.issues.extend(self.commands.issues())
        for entity in self._ids((*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
            self.quality.device(entity, self.hass.states.get(entity))
        active = (self.config["control_enabled"] and not self.manual_hold and not self.interlock
                  and self.decision.status not in ("off", "blocked", "ventilating"))
        self.quality.observe(
            now, self.inputs.temperature, self.decision.target, self.config["deadband"], active,
            predicted, self.config["forecast_minutes"],
            (self.mode, self.decision.target, self.inputs.window, self.inputs.radiator_heating,
             self.inputs.floor_heating, self.inputs.ac_cooling, self.inputs.radiator_fan,
             self.inputs.cooking, self.inputs.kitchen_airflow, self.inputs.shower_exhaust, self.inputs.shower_airflow,
             self.engine.model.current),
            window=self.inputs.window if self.config.get("window_entity") else None,
            controller=self.config["controller"],
            reported=self.inputs.temperature_reported, age=self.inputs.temperature_report_age,
            ventilating=(self.config["control_enabled"] and not self.manual_hold
                         and self.decision.status == "ventilating"))
        self.daily.observe(now, local_now, self.inputs, self.decision.target, self.config["deadband"],
                           active, self.quality, self.commands,
                           tuning=bool(tuning and self.decision.radiator and not self.decision.floor
                                       and not self.decision.preheating and not self.inputs.floor_heating
                                       and self.inputs.radiator_heating and not self.issues))
        self.notifications.enqueue(now)
        self._save()
        decision = asdict(self.decision)
        self.async_set_updated_data(decision)
        if self.debug.enabled:
            self.debug.record(
                "cycle", detached_cycle=True, inputs=asdict(self.inputs), decision=decision, replay=replay,
                quality=self.quality.snapshot(), command_confirmation=self.commands.snapshot(),
                mode=self.mode, override=effective_override, manual_hold=self.manual_hold,
                control_enabled=self.config["control_enabled"],
                owned=sorted(self.owned), exhaust_holds=sorted(self.exhaust_holds),
                issues=list(self.issues), radiator_command=dict(self.radiator_command),
                device_health=dict(self.commands.health), interlock=self.interlock,
                forecast_status=self.forecast_status, fan_status=self.fan_status,
                thermal_model=self.current_model,
                devices={entity: state_snapshot(self.hass.states.get(entity))
                         for entity in self._ids((*SENSOR_FIELDS, *ACTUATOR_FIELDS))})

    def _thermal_regime(self):
        """Use confirmed actions, never requested modes as evidence of heat output."""
        self.regime_reason = "operating_state_unknown"
        if self.inputs.window is None:
            return None
        for key, value in (("cooking_entity", self.inputs.cooking),
                           ("kitchen_exhaust_entity", self.inputs.kitchen_exhaust),
                           ("shower_exhaust_entity", self.inputs.shower_exhaust)):
            if self.config.get(key) and value is None:
                return None
        active = []
        for key, regime, action in (("radiator_entity", "radiator", "heating"),
                                    ("floor_entity", "floor", "heating"),
                                    ("ac_entity", "cooling", "cooling")):
            if not self.config.get(key):
                continue
            if key == "radiator_entity" and self.radiator_heat_source == "surface":
                if self.inputs.radiator_heating is None:
                    return None
                if self.inputs.radiator_heating:
                    active.append(regime)
                continue
            # Switch-like states need not report periodically. An unchanged off
            # or idle state is not a stale numeric temperature measurement.
            state = self._state(key)
            if state is None:
                return None
            actual = state.attributes.get("hvac_action")
            if state.state == "off" or actual in ("idle", "off"):
                continue
            if actual != action:
                return None
            if self._state(key, fresh=True) is None:
                return None
            active.append(regime)
        regime = "+".join(active) if active else "idle"
        if self.config.get("radiator_fan_entity"):
            fans = self._radiator_fan_state()
            if fans is None:
                return None
            if fans:
                regime += "_fan"
                if self.inputs.fan_speed is not None:
                    speed = self.inputs.fan_speed
                    regime += "|speed=" + ("low" if speed <= 33 else "medium" if speed <= 66 else "high")
            ids = self._ids(("radiator_fan_entity",))
            if len(ids) > 1:
                regime += "|fans=" + ",".join(
                    entity for entity in ids if self.hass.states.get(entity).state == "on")
        if (self.inputs.window is not False or self.inputs.kitchen_exhaust
                or self.inputs.shower_exhaust or self.inputs.cooking or self.inputs.weather_condition):
            regime += f"|w={self.inputs.window}|k={round((self.inputs.kitchen_airflow or 0)/10)}"
            regime += f"|s={self.inputs.shower_exhaust}"
            if self.inputs.shower_exhaust and self.inputs.shower_airflow not in (None, 100):
                regime += f"|shower_flow={round(self.inputs.shower_airflow / 10)}"
            regime += f"|cook={self.inputs.cooking}|weather={self.inputs.weather_condition}"
        return regime

    @property
    def current_model(self):
        model = self.engine.model
        return {model.current: dict(model.rates[model.current])} if model.current in model.rates else {}

    @property
    def forecast_status(self):
        if self.estimate_status is not None:
            return self.estimate_status
        status = self.engine.model.forecast_status(
            self.inputs.temperature, self.inputs.outdoor_temperature)
        return self.regime_reason if status == "operating_state_unknown" else status

    @property
    def fan_status(self):
        if not self.config.get("radiator_fan_entity"):
            return "not_configured"
        if not self.config["control_enabled"]:
            return "observation"
        if self.manual_hold:
            return "manual_hold"
        if not self.decision:
            return "no_heat_demand"
        if self.decision.fan_percent:
            fans = self.fan_details
            if fans and all(fan["target_percentage"] == 0 and fan["state"] == "off" for fan in fans):
                return "speed_limit_zero"
            if fans and all(fan["at_target"] for fan in fans):
                return "on"
            return "waiting_or_blocked"
        return self.decision.fan_reason

    @property
    def fan_details(self):
        """Report actual state separately from the controller's requested output."""
        result = []
        for index, entity in enumerate(self._ids(("radiator_fan_entity",)), 1):
            state = self.hass.states.get(entity)
            owned = entity in self.owned
            target = self.decision.fan_percent if self.decision else 0
            variable = entity.startswith("fan.")
            if state and variable:
                target = self._fan_target(entity, state, target)
            result.append({
                "index": index,
                "state": state.state if state else "unavailable",
                "percentage": state.attributes.get("percentage") if state else None,
                "target_percentage": target if state and variable and self.decision else None,
                "at_target": self._fan_at_target(entity, state, target),
                "owned": owned,
                "externally_active": bool(state and state.state == "on" and not owned),
            })
        return result

    def _observe_start(self, entity):
        if entity not in self._pending_starts:
            return
        state = self.hass.states.get(entity)
        if state is None or state.state in ("unknown", "unavailable"):
            return
        standby = self._temperature_only_radiator(entity, state)
        if standby and state.attributes.get("temperature") is None:
            return
        stopped = (self._at_temperature(state, self._standby_setpoint(state))
                   if standby else state.state == "off")
        if not stopped:
            # Late start supersedes any throttle based on the old off state.
            self._pending_starts.pop(entity, None)
            if entity in self._stop_times:
                self.last_commands.pop(entity, None)
                self.failed_commands.pop(entity, None)
                self.commands.cancel(entity)

    def _check_commands(self):
        for entity in tuple(self._pending_starts):
            self._observe_start(entity)
        for result in self.commands.check(self.hass.states, monotonic()):
            if result["outcome"] == "confirmed":
                self.timings.add("confirmation", result["latency_seconds"])
            self.debug.record("command_confirmation", **result)

    @staticmethod
    def _at_temperature(state, target):
        return CommandMonitor.matches("set_temperature", {"temperature": target}, state)

    async def _call(self, entity_id, service, data=None, *, shutdown=False):
        started = monotonic()
        payload = data or {}
        failed = self.failed_commands.get(entity_id)
        # A changed request must not inherit the previous payload's retry delay.
        if failed and failed[:2] != (service, payload):
            failed = None
        if failed and started - failed[2] < failed[3]:
            self.issues.append(f"{entity_id}: command retry delayed after service failure")
            return False
        if not shutdown and self._outdated():
            return False
        state = self.hass.states.get(entity_id)
        if (not shutdown and entity_id != self.config.get("floor_entity")
                and not (service == "set_temperature" and entity_id in self._pending_starts)
                and service in ("set_temperature", "set_percentage", "turn_on")
                and not self._reducing_output(entity_id, service, payload, state)
                and self.commands.delay_adjustment(entity_id, service, started)):
            self.issues.append(f"{entity_id}: adjustment delayed after missing confirmation")
            return False
        pending = self.commands.pending.get((entity_id, service))
        if (service == "set_hvac_mode" and not shutdown and pending
                and pending["payload"] == payload and started - pending["started"] < self.commands.timeout):
            return True
        if state is not None and entity_id in self.owned:
            if shutdown:
                if entity_id in self._pending_starts:
                    self._pending_starts[entity_id] = state.last_reported.timestamp()
            elif ((service in ("set_hvac_mode", "turn_on", "set_percentage") and state.state == "off")
                  or (service == "set_temperature" and self._temperature_only_radiator(entity_id, state)
                      and self._at_temperature(state, self._standby_setpoint(state)))):
                self._pending_starts[entity_id] = state.last_reported.timestamp()
        command_id = self.commands.begin(
            entity_id, service, payload, started,
            report=state.last_reported.timestamp() if state else None, shutdown=shutdown,
            after_report=self._pending_starts.get(entity_id) if shutdown else None,
            ceiling=(TemperatureConverter.convert(self.config["floor_max_temperature"], "°C",
                                                  self.hass.config.units.temperature_unit)
                     if entity_id == self.config.get("floor_entity") and service == "set_temperature" else None))
        self.debug.record("command_start", command_id=command_id,
                          entity_id=entity_id, service=service, payload=data or {})
        try:
            kwargs = {}
            if entity_id in self._ids(EXHAUST_FIELDS):
                context = Context()
                self.exhaust_contexts.append(context.id)
                self.exhaust_contexts = self.exhaust_contexts[-100:]
                kwargs["context"] = context
            deadline = asyncio.timeout(self.config["service_timeout_seconds"])
            async with deadline:
                if not shutdown:
                    self._service_deadlines.add(deadline)
                try:
                    await self.hass.services.async_call(entity_id.split(".")[0], service,
                                                        {"entity_id": entity_id, **payload}, blocking=True, **kwargs)
                finally:
                    self._service_deadlines.discard(deadline)
            self.failed_commands.pop(entity_id, None)
            self.debug.record("command_result", entity_id=entity_id, service=service,
                              command_id=command_id, success=True,
                              duration_ms=round((monotonic() - started) * 1000, 2),
                              state=state_snapshot(self.hass.states.get(entity_id)))
            self._check_commands()
            return True
        except (HomeAssistantError, TimeoutError, ValueError, OSError) as err:
            next_delay = min(failed[3] * 2, 900) if failed else 60
            self.failed_commands[entity_id] = (service, dict(payload), monotonic(), next_delay)
            result = self.commands.failed(entity_id, service, monotonic())
            if result:
                self.debug.record("command_confirmation", **result)
            self.debug.record("command_result", entity_id=entity_id, service=service,
                              command_id=command_id, success=False, error_type=type(err).__name__, error=str(err),
                              payload=payload, state=state_snapshot(self.hass.states.get(entity_id)),
                              delivery_failed="ZIGBEE_DELIVERY_FAILED" in str(err).upper(),
                              duration_ms=round((monotonic() - started) * 1000, 2))
            detail = str(err) or type(err).__name__
            self.issues.append(f"{entity_id}: {detail}")
            _LOGGER.warning("Command %s failed for %s: %s", service, entity_id, detail)
            return False
        finally:
            self.timings.add("service", monotonic() - started)

    def _reducing_output(self, entity, service, payload, state):
        if not state or state.state == "off":
            return False
        if service == "set_temperature":
            current = state.attributes.get("temperature")
            if number(current):
                return (payload["temperature"] > current if entity == self.config.get("ac_entity")
                        else payload["temperature"] < current)
        elif service == "set_percentage":
            current = state.attributes.get("percentage")
            return number(current) and payload["percentage"] < current
        elif "brightness_pct" in payload:
            current = state.attributes.get("brightness")
            return number(current) and payload["brightness_pct"] < current * 100 / 255
        return False

    def _temperature_only_radiator(self, entity_id, state):
        return (entity_id == self.config.get("radiator_entity") and state is not None
                and state.attributes.get("hvac_modes") == ["heat"])

    def _standby_setpoint(self, state):
        """Use the native minimum unless a higher standby value is explicitly configured."""
        try:
            minimum = float(state.attributes["min_temp"])
        except (KeyError, TypeError, ValueError):
            return None
        if not isfinite(minimum):
            return None
        configured = self.config["radiator_standby_temperature"]
        if not number(configured) or not 0 < configured <= 10:
            return minimum
        native = TemperatureConverter.convert(configured, "°C", self.hass.config.units.temperature_unit)
        high = state.attributes.get("max_temp")
        if number(high):
            native = min(native, high)
        step = state.attributes.get("target_temp_step")
        if not number(step) or step <= 0:
            step = 1.0
        target = minimum + max(0, floor((native - minimum) / step + 1e-9)) * step
        # A standby override must never raise an already lower setpoint.
        current = state.attributes.get("temperature")
        if number(current) and current < target and not self._at_temperature(state, target):
            return minimum
        return target

    def _standby_retry_interval(self, entity, state):
        """Back off only while the same heat-only valve is silent."""
        interval = self.commands.timeout
        if self._standby_report != state.last_reported:
            return interval
        failures = self.commands.stats.get(entity, {}).get("consecutive_failures", 0)
        if failures < self.commands.failure_threshold:
            return interval
        exponent = min(5, failures - self.commands.failure_threshold + 1)
        return min(300, interval * 2 ** exponent)

    def _stop_confirmed(self, entity, state, standby=None):
        if state is None:
            return False
        if standby is not None:
            if state.state != "heat" or not self._at_temperature(state, standby):
                return False
        elif state.state != "off":
            return False
        # A cached pre-start OFF report cannot acknowledge a later stop.
        if entity in self._pending_starts:
            last = self.last_commands.get(entity, (None,))[0]
            return (last in (("off",), ("heat", standby))
                    and state.last_reported.timestamp() > self._pending_starts[entity])
        return True

    async def _off(self, entity_id):
        if entity_id not in self.owned:
            return True
        self._stop_times.setdefault(entity_id, self._event_at or perf_counter())
        self._observe_start(entity_id)
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            self.issues.append(f"{entity_id}: waiting for device before shutdown")
            return False
        standby = None
        if self._temperature_only_radiator(entity_id, state):
            standby = self._standby_setpoint(state)
            if standby is None or state.state != "heat":
                self.issues.append(f"{entity_id}: standby requires heat state and valid min_temp")
                return False
        desired = ("heat", standby) if standby is not None else ("off",)
        if not self._stop_confirmed(entity_id, state, standby):
            last, sent_at = self.last_commands.get(entity_id, (None, 0))
            interval = (self._standby_retry_interval(entity_id, state)
                        if standby is not None else self.commands.timeout)
            if last != desired or monotonic() - sent_at >= interval:
                unresolved = entity_id in self._pending_starts
                if standby is not None:
                    self._standby_report = state.last_reported
                    sent = await self._call(entity_id, "set_temperature", {"temperature": standby}, shutdown=True)
                elif entity_id.startswith("climate."):
                    sent = await self._call(entity_id, "set_hvac_mode", {"hvac_mode": "off"}, shutdown=True)
                else:
                    sent = await self._call(entity_id, "turn_off", shutdown=True)
                if sent and entity_id in self.owned and (not unresolved or entity_id in self._pending_starts):
                    self.last_commands[entity_id] = (desired, monotonic())
            state = self.hass.states.get(entity_id)
            if not self._stop_confirmed(entity_id, state, standby):
                # Exhaust state events normally follow the service response.
                # Keep ownership and the stop pending, but do not flag normal latency.
                if (entity_id in self._ids(EXHAUST_FIELDS)
                        and (entity_id, "turn_off") in self.commands.pending
                        and not self.commands.stats[entity_id]["consecutive_failures"]):
                    return False
                if standby is not None:
                    self._standby_status(standby, state, confirmed=False)
                label = "standby setpoint" if standby is not None else "off"
                self.issues.append(f"{entity_id}: waiting for {label} confirmation")
                return False
        if standby is not None:
            self._standby_status(standby, state, confirmed=True)
            self.commands.recovered(entity_id)
        if entity_id == self.config.get("ac_entity"):
            self.ac_stopped = monotonic()
        if (entity_id == self.config.get("radiator_entity") and self.config["learning_enabled"]
                and self.mode == "heat" and not self.manual_hold):
            self.residual.start(self.inputs, monotonic())
        if entity_id in self._stop_times:
            self.timings.add("event_to_stop", perf_counter() - self._stop_times[entity_id])
        self._forget_device(entity_id, keep_failure=True)
        self.exhaust_expected.pop(entity_id, None)
        if entity_id == self.config.get("floor_entity"):
            await self._persist()
        return True

    def _standby_status(self, target, state, *, confirmed):
        unit = self.hass.config.units.temperature_unit
        actual = state.attributes.get("temperature") if state else None
        self.radiator_command = {
            "standby": confirmed, "confirmed": confirmed,
            "setpoint": TemperatureConverter.convert(target, unit, "°C"),
            "reported_setpoint": TemperatureConverter.convert(actual, unit, "°C") if number(actual) else None,
        }
        if not confirmed and state:
            self.radiator_command["last_reported"] = state.last_reported.isoformat()

    async def _release_all(self):
        self._check_exhaust_overrides()
        fans = self.owned.intersection(self._ids(("radiator_fan_entity",)))
        # Stop the floor first, even when a different device has poor connectivity.
        floor_id = self.config.get("floor_entity")
        for entity in sorted(self.owned - fans, key=lambda e: e != floor_id):
            await self._off(entity)
        if fans:
            await self._fan(0)
        return not self.owned

    async def _climate(self, key, enabled, mode, target):
        entity_id = self.config.get(key)
        if not entity_id:
            return True
        if not enabled:
            return await self._off(entity_id)
        if self._outdated():
            return False
        state = self._state(key)
        if state is None:
            return False
        temperature_only = self._temperature_only_radiator(entity_id, state)
        if temperature_only and (self._standby_setpoint(state) is None or state.state != "heat"):
            self.issues.append(f"{key}: requires heat state and valid min_temp")
            return False
        modes = state.attributes.get("hvac_modes", [])
        if (key == "floor_entity" and set(modes) == {"off", "heat_cool"}
                and isinstance(state.attributes.get("temperature"), (int, float))):
            # Some floor thermostats expose their single setpoint in heat_cool.
            mode = "heat_cool"
        if mode not in modes or (not temperature_only and "off" not in modes):
            self.issues.append(f"{key}: requires {mode} and off modes")
            return False
        # Do not seize an already running external appliance on first contact.
        if entity_id not in self.owned and state.state != "off" and not temperature_only:
            self.issues.append(f"{key}: externally active; turn off before transferring control")
            return False
        if key == "ac_entity" and entity_id not in self.owned:
            if monotonic() - self.ac_stopped < self.config["ac_min_off_minutes"] * 60:
                self.issues.append("ac_entity: minimum off interval")
                return False
        # Climate attributes are expressed in HA's configured temperature unit.
        unit = self.hass.config.units.temperature_unit
        local = None
        compensation = 0.0
        if key == "radiator_entity" and self.config["radiator_compensation"]:
            try:
                local = TemperatureConverter.convert(
                    float(state.attributes.get("current_temperature")), unit, "°C")
                if not isfinite(local) or not -20 <= local <= 60:
                    raise ValueError("invalid local temperature")
                if self._state(key, fresh=True) is None:
                    local = None
                elif self.inputs.temperature is not None:
                    compensation = min(10.0, max(0.0, local - self.inputs.temperature))
            except (ValueError, TypeError, HomeAssistantError):
                local = None
        target += compensation
        native = TemperatureConverter.convert(target, "°C", unit)
        low, high = state.attributes.get("min_temp"), state.attributes.get("max_temp")
        step = state.attributes.get("target_temp_step")
        if not isinstance(step, (int, float)) or isinstance(step, bool) or not isfinite(step) or step <= 0:
            # Heat-only TRVs may accept only whole degrees without advertising a
            # step. Do not repeatedly request unrepresentable half-degree values.
            step = 1.0 if temperature_only else 0.5
        if key == "floor_entity":
            # The thermostat closes its own loop on the floor probe.
            limit = TemperatureConverter.convert(self.config["floor_max_temperature"], "°C", unit)
            ceiling = min(limit, high) if high is not None else limit
            origin = low if low is not None else 0
            native = origin + floor((ceiling - origin) / step) * step
            if low is not None and native < low:
                self.issues.append("floor_entity: minimum setpoint exceeds floor limit")
                await self._off(entity_id)
                return False
        else:
            # Do not round a positive heat demand back down to the local reading.
            boost = key == "radiator_entity" and self.decision and self.decision.radiator_boost > 0
            native = (ceil(native / step - 1e-9) if local is not None or boost
                      else round(native / step)) * step
            if boost:
                # Whole-degree valves must see a real increase, within the configured offset.
                cap = self.decision.target + self.config["pid_max_offset"] + compensation
                cap = TemperatureConverter.convert(cap, "°C", unit)
                native = min(native, floor(cap / step + 1e-9) * step)
            if low is not None:
                native = max(native, low)
            if high is not None:
                native = min(native, high)
        if key == "radiator_entity":
            self.radiator_command = {"local_temperature": local,
                                     "compensation_available": local is not None,
                                     "compensation": compensation,
                                     "setpoint": TemperatureConverter.convert(native, unit, "°C")}
            if local is not None and self.radiator_command["setpoint"] <= local:
                self.issues.append("radiator_entity: setpoint limit prevents heat demand")
        desired = (mode, native)
        if temperature_only and self._standby_report is not None:
            # A new heat request supersedes standby even if HA already shows
            # its target or the heat call fails. The next stop must be immediate.
            self._standby_report = None
            self.last_commands.pop(entity_id, None)
            self._stop_times.pop(entity_id, None)
            self.commands.cancel(entity_id)
        at_target = self._at_temperature(state, native)
        if key == "floor_entity" and at_target:
            # Even a tiny overshoot above the configured ceiling is not acceptable.
            at_target = state.attributes["temperature"] <= ceiling
        if state.state == mode and at_target:
            if temperature_only:
                await self._claim(entity_id)
            return True
        failed = self.failed_commands.get(entity_id)
        if (key == "floor_entity" and not at_target and state.state == "off" and failed
                and failed[:2] == ("set_temperature", {"temperature": native})
                and monotonic() - failed[2] < failed[3]):
            self.issues.append(f"{entity_id}: command retry delayed after service failure")
            return False
        if ((key != "floor_entity" or at_target)
                and self.last_commands.get(entity_id, (None, 0))[0] == desired
                and monotonic() - self.last_commands[entity_id][1] < self.commands.timeout):
            return True
        # Ownership is durable before actuation. Repeated attempts need no new write.
        await self._claim(entity_id)
        if self._outdated() or entity_id not in self.owned:
            return False
        if key == "floor_entity":
            # Establish the bounded setpoint before enabling a thermostat that
            # may have retained a higher manual setting while it was off.
            if not at_target:
                pending = ("floor_setpoint", native)
                last, sent_at = self.last_commands.get(entity_id, (None, 0))
                if last != pending or monotonic() - sent_at >= self.commands.timeout:
                    if not await self._call(entity_id, "set_temperature", {"temperature": native}):
                        await self._off(entity_id)
                        return False
                    self.last_commands[entity_id] = (pending, monotonic())
                state = self.hass.states.get(entity_id)
                if (not self._at_temperature(state, native)
                        or state.attributes["temperature"] > ceiling):
                    self.issues.append("floor_entity: waiting for bounded setpoint confirmation")
                    if state is not None and state.state != "off":
                        await self._off(entity_id)
                    return False
            state = self.hass.states.get(entity_id)
            if not self._at_temperature(state, native) or state.attributes["temperature"] > ceiling:
                self.issues.append("floor_entity: setpoint changed before enabling")
                await self._off(entity_id)
                return False
            if state.state != mode and not await self._call(entity_id, "set_hvac_mode", {"hvac_mode": mode}):
                return False
            self.last_commands[entity_id] = (desired, monotonic())
            return True
        if state.state != mode and not await self._call(entity_id, "set_hvac_mode", {"hvac_mode": mode}):
            return False
        success = await self._call(entity_id, "set_temperature", {"temperature": native})
        if success and entity_id in self.owned:
            self.last_commands[entity_id] = (desired, monotonic())
        return success

    def _radiator_fan_state(self):
        states = [self._state("radiator_fan_entity", entity_id=entity)
                  for entity in self._ids(("radiator_fan_entity",))]
        if any(state is None or state.state not in ("on", "off") for state in states):
            return None
        return any(state.state == "on" for state in states)

    async def _fan(self, percent):
        if not percent:
            self.engine.fan_ramp = self.engine.fan_taper = None
        devices = tuple(dict.fromkeys(self._ids(("radiator_fan_entity",))))
        if len(devices) < 2:
            if devices:
                await self._fan_device(devices[0], percent)
            return
        # Keep a slow fan from blocking the others, without flooding one radio.
        limit = asyncio.Semaphore(2)

        async def run(entity):
            async with limit:
                await self._fan_device(entity, percent)

        results = await asyncio.gather(*(run(entity) for entity in devices), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    def _fan_limit(self):
        night = self.inputs.period in (self.config["night_state"], self.config["pre_sleep_state"],
                                       self.config["pre_wake_state"])
        return self.config["night_fan_percent"] if night else self.config["max_fan_percent"]

    def _fan_target(self, entity, state, requested):
        failed = self.failed_commands.get(entity)
        last, _ = self.last_commands.get(entity, (None, 0))
        previous = state.attributes.get("percentage") if state.state == "on" else None
        if failed and failed[0] == "set_percentage":
            previous = failed[1].get("percentage")
        elif last and last[0] == "percentage":
            previous = last[1]
        rising_demand = (self.decision is not None and self.decision.warming_rate is not None
                         and self.decision.warming_rate < 0.6)
        return supported_percentage(requested, self._fan_limit(), state.attributes.get("percentage_step"),
                                    previous, round_up=rising_demand)

    def _fan_at_target(self, entity, state, target):
        if not target:
            return bool(state and state.state == "off")
        if state is None or state.state != "on" or entity not in self.owned:
            return False
        if not entity.startswith("fan."):
            return True
        return (self.commands.matches("set_percentage", {"percentage": target}, state)
                and state.attributes["percentage"] <= self._fan_limit())

    async def _fan_device(self, entity_id, percent):
        if not entity_id or entity_id not in self._ids(("radiator_fan_entity",)):
            return
        exclusive = (self.config["control_enabled"] and self.mode != "off"
                     and self.active)
        if not exclusive:
            # Release previously owned fans once; never adopt external devices
            # while disabled or unloading.
            if not percent:
                await self._off(entity_id)
            return
        state = self._state("radiator_fan_entity", entity_id=entity_id)
        if state is None:
            return
        relay = entity_id.split(".")[0] in ("switch", "light")
        if not relay:
            percent = self._fan_target(entity_id, state, percent)
        if entity_id not in self.owned:
            if not percent and state.state == "off":
                return
            await self._claim(entity_id)
            if entity_id not in self.owned:
                return
        if not percent:
            await self._off(entity_id)
            return
        if self._fan_at_target(entity_id, state, percent):
            return
        desired = ("on",) if relay else ("percentage", percent)
        if (self.last_commands.get(entity_id, (None, 0))[0] == desired
                and monotonic() - self.last_commands[entity_id][1] < self.commands.timeout):
            return
        # A relay only supports on/off; a positive speed request means on.
        success = (await self._call(entity_id, "turn_on") if relay else
                   await self._call(entity_id, "set_percentage", {"percentage": percent}))
        if success:
            self.last_commands[entity_id] = (desired, monotonic())

    async def _stop_conflict(self, reason, wanted):
        """Stop our side even if the opposing appliance became active mid-cycle."""
        self.issues.append(f"interlock: {reason}")
        self.interlock = reason
        for key, enabled in wanted.items():
            entity = self.config.get(key)
            if enabled and entity in self.owned:
                await self._off(entity)
        await self._fan(0)
        return False

    async def _apply(self):
        """Apply outputs; report whether the primary temperature loop is available."""
        d = self.decision
        issue_count = len(self.issues)
        # First release opposite mode; never start the other side after a failed stop.
        wanted = {"floor_entity": d.floor, "radiator_entity": d.radiator, "ac_entity": d.cooling}
        released = True
        for key, enabled in wanted.items():
            if not enabled and self.config.get(key):
                entity_id = self.config[key]
                state = self.hass.states.get(entity_id)
                if self._temperature_only_radiator(entity_id, state) and entity_id not in self.owned:
                    standby = self._standby_setpoint(state)
                    if state.state == "heat" and standby is not None and self._at_temperature(state, standby):
                        self._standby_status(standby, state, confirmed=True)
                        continue
                    await self._claim(entity_id)
                stopped = await self._off(self.config[key])
                outage_reserve = (key == "radiator_entity" and d.floor
                                  and (self.inputs.heating_available is False
                                       or (d.reason == "falling_room_reserve" and
                                           (state is None or state.state in ("unknown", "unavailable")))))
                if not stopped and not outage_reserve:
                    released = False
        if not released:
            return await self._stop_conflict("failed to stop an appliance", wanted)
        # External opposite-mode appliances also block conflicting operation.
        opposite = ("radiator_entity", "floor_entity") if d.cooling else ("ac_entity",)
        for key in opposite:
            if (d.cooling or d.radiator or d.floor) and self.config.get(key):
                state = self.hass.states.get(self.config[key])
                standby = (self._temperature_only_radiator(self.config[key], state)
                           and state.state == "heat"
                           and self._at_temperature(state, self._standby_setpoint(state))
                           and self.inputs.radiator_heating is False)
                surface_hot_or_unknown = (key == "radiator_entity"
                                          and self.radiator_heat_source == "surface"
                                          and self.inputs.radiator_heating is not False)
                if state is None or surface_hot_or_unknown or (state.state != "off" and not standby):
                    return await self._stop_conflict(f"{key} not confirmed off", wanted)
        radiator_ok = await self._climate("radiator_entity", d.radiator, "heat", d.actuator_target or d.target)
        floor_ok = await self._climate("floor_entity", d.floor, "heat", self.config["floor_max_temperature"])
        ac_ok = await self._climate("ac_entity", d.cooling, "cool", d.actuator_target or d.target)
        climate_ok = radiator_ok and floor_ok and ac_ok and len(self.issues) == issue_count
        # A failed valve adjustment does not make an already hot radiator cold.
        # Only fresh surface evidence may bypass that failure, never hvac_action.
        surface_hot = (self.radiator_heat_source == "surface"
                       and self.inputs.radiator_heating is True)
        await self._fan(d.fan_percent if d.radiator and (radiator_ok or surface_hot) else 0)
        return climate_ok

    async def _claim(self, entity):
        if entity in self.owned:
            return
        async with self._store_lock:
            if entity in self.owned or self._outdated():
                return
            self.owned.add(entity)
            state = self.hass.states.get(entity)
            # Include a possible start in the first durable claim. Even a crash
            # between sending the command and receiving the reply must be safe.
            provisional = state is not None and (state.state == "off" or (
                self._temperature_only_radiator(entity, state)
                and self._at_temperature(state, self._standby_setpoint(state))))
            if provisional:
                self._pending_starts[entity] = state.last_reported.timestamp()
            if entity == self.config.get("floor_entity"):
                self._floor_started_at = time()
                self.engine.floor_since = monotonic()
            try:
                await self._write_snapshot()
            except BaseException:
                self._forget_device(entity)
                raise
            finally:
                # The actual service call establishes the live report boundary.
                if provisional:
                    self._pending_starts.pop(entity, None)

    async def _write_snapshot(self):
        key = self._storage_key()
        revision = (self.quality.controller_revision, self.daily.revision)
        await self.store.async_save(self._snapshot())
        self._mark_saved(key, revision)

    async def _persist(self):
        async with self._store_lock:
            await self._write_snapshot()

    async def _apply_exhaust(self):
        await self._exhaust("shower_exhaust_entity", self.decision.shower_airflow_percent)
        await self._exhaust("kitchen_exhaust_entity", self.decision.kitchen_airflow_percent)

    def _exhaust_output(self, key, entity, state, airflow):
        """Return the service, motor setting and fraction of a five-minute cycle."""
        kitchen = key == "kitchen_exhaust_entity"
        quiet = kitchen and self.inputs.period in (self.config["night_state"], self.config["pre_sleep_state"],
                                                   self.config["pre_wake_state"]) and airflow < 100
        limited = bool(self.decision and self.decision.airing_stage == "limited" and airflow < 100)
        variable = entity.startswith("fan.") and bool(state.attributes.get("supported_features", 0) & 1)
        dimmer = entity.startswith("light.") and any(
            mode not in ("onoff", "unknown") for mode in state.attributes.get("supported_color_modes", []))
        if not (variable or dimmer):
            duty = 0 if quiet else (airflow / 100 if limited else 1)
            return "turn_on", {}, duty

        curve = speed_curve(self.config["kitchen_speed_curve"]) if kitchen else [(0, 0), (100, 100)]
        motor = interpolate(airflow, curve, inverse=True)
        duty = 1.0
        if limited or quiet:
            maximum = floor(motor)
            step = state.attributes.get("percentage_step") if variable else 1
            command = supported_percentage(maximum, maximum, step)
            if not command:
                # Even the lowest speed exceeds the cap. A quiet kitchen stays off.
                command = supported_percentage(1, 100, step)
                duty = 0 if quiet else min(1.0, airflow / interpolate(command, curve))
        else:
            command = round(motor)
        if variable:
            return "set_percentage", {"percentage": command}, duty
        return "turn_on", {"brightness_pct": command}, duty

    async def _exhaust(self, key, airflow):
        entity = self.config.get(key)
        if not entity:
            return
        state = self._state(key)
        if state is None:
            self.exhaust_duty_since.pop(entity, None)
            return
        if state.state == "off":
            self.exhaust_holds.discard(entity)
        if entity in self.exhaust_holds:
            self.exhaust_duty_since.pop(entity, None)
            return
        if key == "kitchen_exhaust_entity" and self.inputs.window is not True:
            airflow = 0
        if not airflow:
            self.exhaust_duty_since.pop(entity, None)
            await self._off(entity)
            if entity not in self.owned:
                self.exhaust_expected.pop(entity, None)
            return
        if entity not in self.owned and state.state != "off":
            self.exhaust_duty_since.pop(entity, None)
            return
        service, payload, duty = self._exhaust_output(key, entity, state, airflow)
        if 0 < duty < 1:
            now = monotonic()
            started = self.exhaust_duty_since.setdefault(entity, now)
            if (now - started) % 300 >= 300 * duty:
                await self._off(entity)
                return
        else:
            self.exhaust_duty_since.pop(entity, None)
        if not duty:
            await self._off(entity)
            return
        desired = (service, payload)
        last, sent_at = self.last_commands.get(entity, (None, 0))
        if last == desired and entity in self.owned:
            if self.commands.matches(service, payload, state) or monotonic() - sent_at < self.commands.timeout:
                return
        if entity not in self.owned:
            await self._claim(entity)
            if entity not in self.owned or entity in self.exhaust_holds:
                return
        if await self._call(entity, service, payload):
            self.last_commands[entity] = (desired, monotonic())
            state = self.hass.states.get(entity)
            if state and state.state == "on":
                self.exhaust_expected[entity] = self._exhaust_signature(state)

    async def async_set_mode(self, mode):
        self.debug.record("user_action", action="set_mode", value=mode)
        if mode == "off":
            for entity in self.owned:
                self._stop_times.setdefault(entity, perf_counter())
        self._invalidate(urgent=mode == "off")
        self._off_requests += int(mode == "off")
        try:
            async with self.lock:
                self.mode = mode
                self.manual_hold = False
                if mode == "off":
                    self.override = None
        finally:
            self._off_requests -= int(mode == "off")
        await self.async_tick()

    async def async_set_target(self, target):
        self.debug.record("user_action", action="set_target", value=target)
        self._invalidate()
        async with self.lock:
            self.override = target
            self.override_period = self.inputs.period
        await self.async_tick()

    async def async_resume_schedule(self):
        self.debug.record("user_action", action="resume_schedule")
        self._invalidate()
        async with self.lock:
            self.override = None
            self.manual_hold = False
            self.exhaust_holds.clear()
        await self.async_tick()

    async def async_stop(self):
        self._stopping = True
        self._invalidate(urgent=True)
        try:
            return await self._shutdown()
        finally:
            self._stopping = False

    async def _shutdown(self):
        async with self.lock:
            if not await self._release_all():
                self.debug.record("stop_blocked", issues=list(self.issues))
                await self._persist()
                _LOGGER.warning("Unload postponed until shutdown is confirmed for %s",
                                ", ".join(sorted(self.owned)))
                return False
            self.active = False
            await self.notifications.async_close()
            if self._weather_task is not None and not self._weather_task.done():
                self._weather_task.cancel()
            await self._persist()
            self.debug.record("session_stop")
            return True
