"""State acquisition, serialized decisions and conservative HA actuation."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
import logging
from math import ceil, floor, isfinite
from time import monotonic, time

from homeassistant.core import callback, Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import ACTUATOR_FIELDS, DEFAULTS, DOMAIN, SENSOR_FIELDS, EXHAUST_FIELDS, INFLUENCE_DEFAULTS, entity_ids
from .engine import Engine, Inputs
from .ventilation import speed_curve, interpolate, supported_percentage
from .notifications import ComfortNotifications
from .debug_recorder import DebugRecorder, state_snapshot
from .monitoring import CommandMonitor, QualityMetrics
from .replay import checkpoint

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
        self.engine = Engine(self.config)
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
        self.radiator_heat_state = None
        self.notifications = ComfortNotifications(self)
        self.manual_hold = False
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
        self.mode = saved.get("mode", "heat")
        if self.mode not in ("off", "heat", "cool"):
            self.mode = "off"
        self.override = saved.get("override")
        self.override_period = saved.get("override_period")
        # Restore climate ownership; exhaust commands while offline cannot be attributed.
        configured = set(entity_ids(self.config, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS)))
        exhaust_entities = {self.config.get(k) for k in EXHAUST_FIELDS}
        self.owned = (set(saved.get("owned", [])) & configured) - exhaust_entities
        self.exhaust_holds = set(saved.get("exhaust_holds", [])) & configured
        self.exhaust_expected = {k: tuple(v) for k, v in saved.get("exhaust_expected", {}).items() if k in self.owned}
        self.manual_hold = bool(saved.get("manual_hold", False))
        self.engine.floor_locked = bool(saved.get("floor_locked", False))
        if saved.get("floor_started_at") is not None:
            self.engine.floor_since = monotonic() - max(0, time() - saved["floor_started_at"])
            self.engine.deficit_since = monotonic() - self.config["floor_delay_minutes"] * 60

    def _snapshot(self):
        return {
            "model_sources": self._model_sources(),
            "notifications": self.notifications.snapshot(),
            "thermal_model": {key: dict(value) for key, value in self.engine.model.rates.items()},
            "mode": self.mode, "override": self.override,
            "override_period": self.override_period, "owned": sorted(self.owned),
            "manual_hold": self.manual_hold, "floor_locked": self.engine.floor_locked,
            "exhaust_holds": sorted(self.exhaust_holds),
            "exhaust_expected": self.exhaust_expected,
            "floor_started_at": (time() - (monotonic() - self.engine.floor_since)
                                 if self.engine.floor_since is not None else None),
        }

    def _model_sources(self):
        """Changing sensors/appliances invalidates coefficients from the old room setup."""
        return {key: self.config.get(key) for key in (
            *SENSOR_FIELDS, *ACTUATOR_FIELDS, "kitchen_speed_curve",
            *INFLUENCE_DEFAULTS, "radiator_hot_delta", "radiator_cold_delta")}

    def _save(self):
        self.store.async_delay_save(self._snapshot, 1)

    @callback
    def start(self):
        watched = entity_ids(self.config, (*SENSOR_FIELDS, *ACTUATOR_FIELDS))
        self.entry.async_on_unload(async_track_state_change_event(self.hass, watched, self._changed))
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._request_tick, timedelta(seconds=30)))
        self.active = True
        self._request_tick()

    @callback
    def _request_tick(self, _now=None):
        if self._tick_queued or not self.active:
            return
        self._tick_queued = True
        self.hass.async_create_task(self.async_tick(queued=True), eager_start=False)

    @callback
    def _changed(self, event):
        if not self.active:
            return
        new = event.data.get("new_state")
        old = event.data.get("old_state")
        entity = event.data["entity_id"]
        if entity in entity_ids(self.config, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
            if entity not in self.quality.device_states:
                self.quality.device(entity, old)
            self.quality.device(entity, new)
        if self.debug.enabled:
            self.debug.record("state_changed", entity_id=entity,
                              old=state_snapshot(old), new=state_snapshot(new))
        if (new and entity in {self.config.get(k) for k in EXHAUST_FIELDS}
                and (new.context.id in self.exhaust_contexts or new.context.parent_id in self.exhaust_contexts)
                and entity in self.owned):
            self.exhaust_expected[entity] = self._exhaust_signature(new)
        if (new and old and entity in {self.config.get(k) for k in EXHAUST_FIELDS}
                and (self._exhaust_signature(new) != self._exhaust_signature(old)
                     or new.context.id != old.context.id)
                and new.state in ("on", "off")
                and new.context.id not in self.exhaust_contexts
                and new.context.parent_id not in self.exhaust_contexts):
            self.owned.discard(entity)
            self.commands.cancel(entity)
            if new.state == "on":
                self.exhaust_holds.add(entity)
            else:
                self.exhaust_holds.discard(entity)
            self.exhaust_expected.pop(entity, None)
            self.exhaust_duty_since.pop(entity, None)
            self.last_commands.pop(entity, None)
            self._save()
        if (new and old and event.data["entity_id"] == self.config.get("ac_entity")
                and new.state == "off" and old.state != "off"):
            self.ac_stopped = monotonic()
        # User-originated physical edits suspend automatic management until resume.
        if (new and event.data["entity_id"] in set(entity_ids(self.config, ACTUATOR_FIELDS))
                and entity not in entity_ids(self.config, ("radiator_fan_entity",))
                and new.context.user_id is not None and new.context.parent_id is None):
            self.manual_hold = True
            self.commands.cancel(entity)
            self.owned.discard(event.data["entity_id"])
            self._save()
        # Fan changes never suspend the controller. A changed output invalidates
        # the successful-command throttle so the next cycle can restore it.
        if entity in entity_ids(self.config, ("radiator_fan_entity",)) and new:
            last = self.last_commands.get(entity, (None, 0))[0]
            if last:
                matches = (new.state == "off" if last == ("off",) else
                           new.state == "on" and (last == ("on",) or
                           self.commands.matches("set_percentage", {"percentage": last[1]}, new)))
                if not matches:
                    self.last_commands.pop(entity, None)
        self._check_commands()
        self._request_tick()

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
                    self.owned.discard(entity)
                    self.commands.cancel(entity)
                    if state.state == "on":
                        self.exhaust_holds.add(entity)
                    else:
                        self.exhaust_holds.discard(entity)
                    self.exhaust_expected.pop(entity, None)
                    self.last_commands.pop(entity, None)

    @callback
    def _request_weather(self):
        entity = self.config.get("weather_entity")
        if not entity:
            return
        state = self.hass.states.get(entity)
        if state is None or state.state in ("unknown", "unavailable"):
            # HA may load this integration before the weather platform.
            self.weather_rows = []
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
        now = dt_util.utcnow()
        points = [(0.0, current)]
        for row in self.weather_rows:
            if not isinstance(row, dict) or not isinstance(row.get("datetime"), str):
                continue
            try:
                stamp = datetime.fromisoformat(row["datetime"].replace("Z", "+00:00"))
                seconds = (stamp - now).total_seconds()
                temp = number(row.get("temperature"), True)
                if 0 < seconds <= 10800 and temp is not None:
                    points.append((seconds, temp))
            except (KeyError, ValueError, TypeError):
                continue
        points.sort()
        horizon = self.config["forecast_minutes"] * 60
        for (t0, v0), (t1, v1) in zip(points, points[1:]):
            if t0 <= horizon <= t1:
                data.weather_temperature_delta = v0 + (v1-v0)*(horizon-t0)/(t1-t0) - current
                break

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
        data.radiator_heating = self._radiator_heating(data)
        self._weather_inputs(data)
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
        async with self.lock:
            if queued:
                # Events during service I/O can request one pass over the newest states.
                self._tick_queued = False
            if not self.active:
                return
            self.issues = []
            self._check_commands()
            self.radiator_command = {}
            self._check_exhaust_overrides()
            self._request_weather()
            if self.weather_error:
                self.issues.append(f"weather forecast: {self.weather_error}")
            self.inputs = self._read()
            for entity in entity_ids(self.config, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
                self.quality.device(entity, self.hass.states.get(entity))
            now = monotonic()
            self.engine.model.observe(
                self.inputs.temperature, self.inputs.outdoor_temperature,
                self._thermal_regime(), now, self.config["learning_enabled"])
            if self.inputs.period != self.override_period and self.override is not None:
                self.override = None
            if self.manual_hold or not self.config["control_enabled"]:
                self.engine.pid.reset()
                self.engine.fan_ramp = None
            predicted, self.estimate_status = self.engine.model.estimate(
                self.inputs, self.config["forecast_minutes"], self.config)
            replay = checkpoint(self.engine, now, predicted) if self.debug.enabled else None
            self.decision = self.engine.evaluate(
                self.inputs, now, self.mode, self.override, predicted_temperature=predicted)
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
                await self._fan(0)
                exhaust_to_stop = set(self.exhaust_duty_since)
                if self.decision.airing_stage != "normal":
                    exhaust_to_stop.update(self.owned.intersection(entity_ids(self.config, EXHAUST_FIELDS)))
                for entity in exhaust_to_stop:
                    if await self._off(entity):
                        self.exhaust_duty_since.pop(entity, None)
            # A rejected request cannot consume the floor's runtime allowance.
            # Ownership starts before the first service call, so ambiguous or
            # partially successful starts still count towards the safety limit.
            if self.decision.floor and self.config["floor_entity"] not in self.owned:
                self.engine.floor_since = None
            self._check_commands()
            self.issues.extend(self.commands.issues())
            for entity in entity_ids(self.config, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS)):
                self.quality.device(entity, self.hass.states.get(entity))
            self.quality.observe(
                now, self.inputs.temperature, self.decision.target, self.config["deadband"],
                self.config["control_enabled"] and not self.manual_hold
                and self.decision.status not in ("off", "blocked", "ventilating"),
                predicted, self.config["forecast_minutes"],
                (self.mode, self.decision.target, self.inputs.window, self.inputs.radiator_heating,
                 self.inputs.floor_heating, self.inputs.ac_cooling, self.inputs.radiator_fan,
                 self.inputs.cooking, self.inputs.kitchen_airflow, self.inputs.shower_exhaust, self.inputs.shower_airflow),
                window=self.inputs.window if self.config.get("window_entity") else None,
                ventilating=(self.config["control_enabled"] and not self.manual_hold
                             and self.decision.status == "ventilating"))
            await self.notifications.async_update(now)
            self._save()
            self.async_set_updated_data(asdict(self.decision))
            if self.debug.enabled:
                self.debug.record(
                    "cycle", inputs=asdict(self.inputs), decision=asdict(self.decision), replay=replay,
                    quality=self.quality.snapshot(), command_confirmation=self.commands.snapshot(),
                    mode=self.mode, override=self.override, manual_hold=self.manual_hold,
                    control_enabled=self.config["control_enabled"],
                    owned=sorted(self.owned), exhaust_holds=sorted(self.exhaust_holds),
                    issues=list(self.issues), radiator_command=self.radiator_command,
                    forecast_status=self.forecast_status, fan_status=self.fan_status,
                    thermal_model=self.engine.model.rates,
                    devices={entity: state_snapshot(self.hass.states.get(entity))
                             for entity in entity_ids(self.config, (*SENSOR_FIELDS, *ACTUATOR_FIELDS))})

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
            ids = entity_ids(self.config, ("radiator_fan_entity",))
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
        for index, entity in enumerate(entity_ids(self.config, ("radiator_fan_entity",)), 1):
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

    def _check_commands(self):
        for result in self.commands.check(self.hass.states, monotonic()):
            self.debug.record("command_confirmation", **result)

    async def _call(self, entity_id, service, data=None):
        started = monotonic()
        payload = data or {}
        failed = self.failed_commands.get(entity_id)
        # A changed request (especially shutdown) must not inherit a retry delay.
        if failed and failed[:2] != (service, payload):
            failed = None
        if failed and started - failed[2] < failed[3]:
            self.issues.append(f"{entity_id}: command retry delayed after service failure")
            return False
        command_id = self.commands.begin(entity_id, service, data or {}, started)
        self.debug.record("command_start", command_id=command_id,
                          entity_id=entity_id, service=service, payload=data or {})
        try:
            kwargs = {}
            if entity_id in {self.config.get(k) for k in EXHAUST_FIELDS}:
                context = Context()
                self.exhaust_contexts.append(context.id)
                self.exhaust_contexts = self.exhaust_contexts[-100:]
                kwargs["context"] = context
            await self.hass.services.async_call(entity_id.split(".")[0], service,
                                                {"entity_id": entity_id, **(data or {})}, blocking=True, **kwargs)
            self.failed_commands.pop(entity_id, None)
            self.debug.record("command_result", entity_id=entity_id, service=service,
                              command_id=command_id, success=True,
                              duration_ms=round((monotonic() - started) * 1000, 2),
                              state=state_snapshot(self.hass.states.get(entity_id)))
            self._check_commands()
            return True
        except (HomeAssistantError, TimeoutError, ValueError) as err:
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

    def _temperature_only_radiator(self, entity_id, state):
        return (entity_id == self.config.get("radiator_entity") and state is not None
                and state.attributes.get("hvac_modes") == ["heat"])

    @staticmethod
    def _minimum_setpoint(state):
        """Use the device's native minimum, never guess a shutdown temperature."""
        try:
            minimum = float(state.attributes["min_temp"])
            return minimum if isfinite(minimum) else None
        except (KeyError, TypeError, ValueError):
            return None

    async def _radiator_standby(self, entity_id, state):
        minimum = self._minimum_setpoint(state)
        if minimum is None or state.state != "heat":
            self.issues.append(f"{entity_id}: standby requires heat state and valid min_temp")
            return False
        desired = ("heat", minimum)
        if state.attributes.get("temperature") != minimum:
            last, sent_at = self.last_commands.get(entity_id, (None, 0))
            if last != desired or monotonic() - sent_at >= 60:
                if await self._call(entity_id, "set_temperature", {"temperature": minimum}):
                    self.last_commands[entity_id] = (desired, monotonic())
            state = self.hass.states.get(entity_id)
            if state is None or state.attributes.get("temperature") != minimum:
                self.issues.append(f"{entity_id}: waiting for minimum setpoint confirmation")
                return False
        self.radiator_command = {"standby": True,
                                 "setpoint": TemperatureConverter.convert(
                                     minimum, self.hass.config.units.temperature_unit, "°C")}
        self.owned.discard(entity_id)
        self.last_commands.pop(entity_id, None)
        return True

    async def _off(self, entity_id):
        if entity_id not in self.owned:
            return True
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            self.issues.append(f"{entity_id}: waiting for device before shutdown")
            return False
        if self._temperature_only_radiator(entity_id, state):
            return await self._radiator_standby(entity_id, state)
        success = state is not None and state.state == "off"
        if not success:
            last, sent_at = self.last_commands.get(entity_id, (None, 0))
            if last != ("off",) or monotonic() - sent_at >= 60:
                if entity_id.startswith("climate."):
                    sent = await self._call(entity_id, "set_hvac_mode", {"hvac_mode": "off"})
                else:
                    sent = await self._call(entity_id, "turn_off")
                if sent:
                    self.last_commands[entity_id] = (("off",), monotonic())
            state = self.hass.states.get(entity_id)
            success = state is not None and state.state == "off"
            if not success:
                self.issues.append(f"{entity_id}: waiting for off confirmation")
        if success:
            self.owned.discard(entity_id)
            self.exhaust_expected.pop(entity_id, None)
            self.last_commands.pop(entity_id, None)
            if entity_id == self.config.get("ac_entity"):
                self.ac_stopped = monotonic()
        return success

    async def _release_all(self):
        self._check_exhaust_overrides()
        results = [await self._off(entity_id) for entity_id in list(self.owned)]
        return all(results)

    async def _climate(self, key, enabled, mode, target):
        entity_id = self.config.get(key)
        if not entity_id:
            return True
        if not enabled:
            return await self._off(entity_id)
        state = self._state(key)
        if state is None:
            return False
        temperature_only = self._temperature_only_radiator(entity_id, state)
        if temperature_only and (self._minimum_setpoint(state) is None or state.state != "heat"):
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
            native = (ceil(native / step - 1e-9) if local is not None
                      else round(native / step)) * step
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
        current = (state.state, state.attributes.get("temperature"))
        if temperature_only and entity_id not in self.owned:
            # This device is always in heat mode; selecting it transfers setpoint control.
            self.owned.add(entity_id)
            await self._persist()
        if desired == current:
            return True
        if ((key != "floor_entity" or current[1] == native)
                and self.last_commands.get(entity_id, (None, 0))[0] == desired
                and monotonic() - self.last_commands[entity_id][1] < 60):
            return True
        # Record ownership before actuation: a partially successful command needs cleanup.
        self.owned.add(entity_id)
        await self._persist()
        if key == "floor_entity":
            # Establish the bounded setpoint before enabling a thermostat that
            # may have retained a higher manual setting while it was off.
            if current[1] != native:
                pending = ("floor_setpoint", native)
                last, sent_at = self.last_commands.get(entity_id, (None, 0))
                if last != pending or monotonic() - sent_at >= 60:
                    if not await self._call(entity_id, "set_temperature", {"temperature": native}):
                        await self._off(entity_id)
                        return False
                    self.last_commands[entity_id] = (pending, monotonic())
                state = self.hass.states.get(entity_id)
                if state is None or state.attributes.get("temperature") != native:
                    self.issues.append("floor_entity: waiting for bounded setpoint confirmation")
                    if state is not None and state.state != "off":
                        await self._off(entity_id)
                    return False
            if state.state != mode and not await self._call(entity_id, "set_hvac_mode", {"hvac_mode": mode}):
                return False
            self.last_commands[entity_id] = (desired, monotonic())
            return True
        if state.state != mode and not await self._call(entity_id, "set_hvac_mode", {"hvac_mode": mode}):
            return False
        success = await self._call(entity_id, "set_temperature", {"temperature": native})
        if success:
            self.last_commands[entity_id] = (desired, monotonic())
        return success

    def _radiator_fan_state(self):
        states = [self._state("radiator_fan_entity", entity_id=entity)
                  for entity in entity_ids(self.config, ("radiator_fan_entity",))]
        if any(state is None or state.state not in ("on", "off") for state in states):
            return None
        return any(state.state == "on" for state in states)

    async def _fan(self, percent):
        if not percent:
            self.engine.fan_ramp = None
        for entity in dict.fromkeys(entity_ids(self.config, ("radiator_fan_entity",))):
            await self._fan_device(entity, percent)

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
        return supported_percentage(requested, self._fan_limit(), state.attributes.get("percentage_step"), previous)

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
        if not entity_id or entity_id not in entity_ids(self.config, ("radiator_fan_entity",)):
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
            self.owned.add(entity_id)
            try:
                await self._persist()
            except BaseException:
                self.owned.discard(entity_id)
                raise
        if not percent:
            await self._off(entity_id)
            return
        if self._fan_at_target(entity_id, state, percent):
            return
        desired = ("on",) if relay else ("percentage", percent)
        if (self.last_commands.get(entity_id, (None, 0))[0] == desired
                and monotonic() - self.last_commands[entity_id][1] < 60):
            return
        # A relay only supports on/off; a positive speed request means on.
        success = (await self._call(entity_id, "turn_on") if relay else
                   await self._call(entity_id, "set_percentage", {"percentage": percent}))
        if success:
            self.last_commands[entity_id] = (desired, monotonic())

    async def _apply(self):
        """Apply outputs; report whether the primary temperature loop is available."""
        d = self.decision
        issue_count = len(self.issues)
        # First release opposite mode; never start the other side after a failed stop.
        wanted = {"radiator_entity": d.radiator, "floor_entity": d.floor, "ac_entity": d.cooling}
        released = True
        for key, enabled in wanted.items():
            if not enabled and self.config.get(key):
                entity_id = self.config[key]
                state = self.hass.states.get(entity_id)
                if self._temperature_only_radiator(entity_id, state) and entity_id not in self.owned:
                    self.owned.add(entity_id)
                    await self._persist()
                stopped = await self._off(self.config[key])
                outage_reserve = (key == "radiator_entity" and d.floor
                                  and self.inputs.heating_available is False)
                if not stopped and not outage_reserve:
                    released = False
        if not released:
            self.issues.append("interlock: failed to stop an appliance")
            await self._fan(0)
            return False
        # External opposite-mode appliances also block conflicting operation.
        opposite = ("radiator_entity", "floor_entity") if d.cooling else ("ac_entity",)
        for key in opposite:
            if (d.cooling or d.radiator or d.floor) and self.config.get(key):
                state = self.hass.states.get(self.config[key])
                standby = (self._temperature_only_radiator(self.config[key], state)
                           and state.state == "heat"
                           and self._minimum_setpoint(state) is not None
                           and state.attributes.get("temperature") == self._minimum_setpoint(state)
                           and self.inputs.radiator_heating is False)
                surface_hot_or_unknown = (key == "radiator_entity"
                                          and self.radiator_heat_source == "surface"
                                          and self.inputs.radiator_heating is not False)
                if state is None or surface_hot_or_unknown or (state.state != "off" and not standby):
                    self.issues.append(f"interlock: {key} not confirmed off")
                    await self._fan(0)
                    return False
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

    async def _persist(self):
        await self.store.async_save(self._snapshot())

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
            if self.commands.matches(service, payload, state) or monotonic() - sent_at < 60:
                return
        if entity not in self.owned:
            self.owned.add(entity)
            try:
                await self._persist()
            except BaseException:
                self.owned.discard(entity)
                raise
        if await self._call(entity, service, payload):
            self.last_commands[entity] = (desired, monotonic())
            state = self.hass.states.get(entity)
            if state and state.state == "on":
                self.exhaust_expected[entity] = self._exhaust_signature(state)

    async def async_set_mode(self, mode):
        self.debug.record("user_action", action="set_mode", value=mode)
        async with self.lock:
            self.mode = mode
            self.manual_hold = False
            if mode == "off":
                self.override = None
        await self.async_tick()

    async def async_set_target(self, target):
        self.debug.record("user_action", action="set_target", value=target)
        async with self.lock:
            self.override = target
            self.override_period = self.inputs.period
        await self.async_tick()

    async def async_resume_schedule(self):
        self.debug.record("user_action", action="resume_schedule")
        async with self.lock:
            self.override = None
            self.manual_hold = False
            self.exhaust_holds.clear()
        await self.async_tick()

    async def async_stop(self):
        async with self.lock:
            if not await self._release_all():
                self.debug.record("stop_blocked", issues=list(self.issues))
                await self._persist()
                _LOGGER.warning("Unload postponed until shutdown is confirmed for %s",
                                ", ".join(sorted(self.owned)))
                return False
            self.active = False
            if self._weather_task is not None and not self._weather_task.done():
                self._weather_task.cancel()
            await self._persist()
            self.debug.record("session_stop")
            return True
