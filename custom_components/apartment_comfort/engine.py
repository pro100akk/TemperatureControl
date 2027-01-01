"""Deterministic policy, independent of HA. All timestamps are monotonic seconds."""

from dataclasses import dataclass, field
from math import ceil, exp, isfinite

from .const import DEFAULTS, PERIODS
from .adaptive import PID, ThermalModel


def absolute_humidity(temperature: float, relative_humidity: float) -> float:
    """Return water concentration in g/m3, for ventilation comparison only."""
    vapor_pressure = 6.112 * exp(17.67 * temperature / (temperature + 243.5))
    return 216.7 * vapor_pressure * relative_humidity / 100 / (273.15 + temperature)


@dataclass
class Inputs:
    temperature: float | None = None
    period: str | None = None
    window: bool | None = False
    heating_available: bool | None = True
    presence: bool | None = None
    outdoor_temperature: float | None = None
    pipe_temperature: float | None = None
    radiator_temperature: float | None = None
    radiator_heating: bool | None = None
    radiator_fan: bool | None = None
    floor_heating: bool | None = None
    ac_cooling: bool | None = None
    room_humidity: float | None = None
    shower_humidity: float | None = None
    outdoor_humidity: float | None = None
    co2: float | None = None
    cooking: bool | None = None
    computer_power: float | None = None
    shower_exhaust: bool | None = None
    kitchen_exhaust: bool | None = None
    kitchen_airflow: float | None = None
    weather_condition: str | None = None
    weather_temperature_delta: float = 0.0
    shower_airflow: float | None = None
    temperature_reported: float | None = None
    temperature_report_age: float | None = None
    pre_sleep_minutes: float | None = None
    forecast_ready: bool = False
    residual_rise: float | None = None
    fan_speed: float | None = None
    wake_at: float | None = None
    wake_minutes: float | None = None
    warmup_minutes: int | None = None
    bedtime_minutes: int | None = None
    bedtime_forecast: float | None = None
    shower_rising: bool = False
    room_rate: float | None = None
    co2_rate: float | None = None


@dataclass
class Decision:
    target: float | None
    status: str
    reason: str
    demand_percent: float = 0.0
    actuator_target: float | None = None
    predicted_temperature: float | None = None
    radiator: bool = False
    fan_percent: int = 0
    fan_reason: str = "no_heat_demand"
    floor: bool = False
    cooling: bool = False
    recommendation: str = "none"
    ventilation_reasons: list[str] = field(default_factory=list)
    exhaust_recommendations: list[str] = field(default_factory=list)
    kitchen_airflow_percent: float = 0
    shower_requested: bool = False
    airing_stage: str = "normal"
    shower_airflow_percent: float = 0
    radiator_boost: float = 0
    warming_rate: float | None = None
    preheating: bool = False
    temperature_minutes: int | None = None
    co2_minutes: int | None = None
    airing_minutes: int | None = None


class Engine:
    def __init__(self, config: dict):
        self.config = DEFAULTS | config
        self.pid = PID()
        self.model = ThermalModel()
        self.heating = False
        self.cooling = False
        self.deficit_since: float | None = None
        self.floor_since: float | None = None
        self.room_samples: list[tuple[float, float]] = []
        self.coast_until = None
        self.coast_target = None
        self.floor_locked = False
        self.fan_ramp = None
        self.fan_taper = None
        self.preheat_alarm = None
        self.airing_stage = "normal"
        self.air_flags = {"co2": False, "humidity": False, "shower": False, "kitchen_cooling": False}

    def _ramp_fan(self, data, d, maximum, now, compensate):
        """Adjust both outputs from confirmed ten-minute warming intervals."""
        base, target = d.fan_percent, d.target
        ramp = self.fan_ramp
        if (ramp is None or ramp["target"] != target or ramp["maximum"] != maximum
                or not 0 <= now - ramp["last"] <= 300 or ramp.get("window", data.window) != data.window
                or ("stamp" not in ramp and data.temperature_reported is not None)):
            ramp = self.fan_ramp = dict(target=target, maximum=maximum, start=now, base=base, last=now)
            ramp.update(window=data.window, minimum=base, boost=0.0, stamp=None, rate=None)
        ramp["last"] = now
        stamp = data.temperature_reported
        if stamp is None:
            # Old replay files do not carry room report times.
            return int(min(maximum, max(base, ramp["base"] + 5 * int((now - ramp["start"]) // 600))))
        if data.radiator_fan is not True or not 0 <= (data.temperature_report_age or 0) <= 300:
            self.fan_ramp = None
            return base
        if ramp["stamp"] is None or not 0 <= stamp - ramp["stamp"] <= 300:
            ramp.update(stamp=stamp, since=stamp, temperature=data.temperature, count=1,
                        minimum=base, rate=None, boost=0.0)
        if stamp > ramp["stamp"]:
            ramp.update(stamp=stamp, count=ramp["count"] + 1)
            elapsed = stamp - ramp["since"]
            if elapsed >= 600 and ramp["count"] >= 3:
                rate = round((data.temperature - ramp["temperature"]) * 3600 / elapsed, 3)
                measured = (data.fan_speed or 0) - (self.config["airing_fan_boost"] if compensate else 0)
                previous = max(ramp["minimum"], base, measured)
                step = 10 if rate <= 0 else 5 if rate < 0.6 else 0
                boost = ramp["boost"] + (0.5 if rate <= 0 else 0)
                ramp.update(since=stamp, temperature=data.temperature, count=1, rate=rate,
                            minimum=min(maximum, previous + step),
                            boost=min(self.config["pid_max_offset"], boost))
        d.warming_rate = ramp["rate"]
        before = d.actuator_target
        d.actuator_target = min(target + self.config["pid_max_offset"], before + ramp["boost"])
        d.radiator_boost = round(d.actuator_target - before, 3)
        return int(min(maximum, max(base, ramp["minimum"])))

    def target(self, period: str | None, override: float | None) -> float | None:
        if override is not None:
            return override
        for key in PERIODS:
            if period == self.config[f"{key}_state"]:
                return float(self.config[f"{key}_temperature"])
        return None

    def _airing_stage(self, data, target):
        temperature = data.temperature
        if temperature is None or not isfinite(temperature):
            return "paused"
        minimum = self.config["window_min_temperature"]
        # A missing outdoor reading must not disable protection against cold air.
        outside = data.outdoor_temperature
        cooling_air = outside is None or not isfinite(outside) or outside < temperature
        if cooling_air and target is not None:
            minimum = max(minimum, target - self.config["airing_max_drop"])
        if temperature <= minimum or (self.airing_stage == "paused" and temperature < minimum + 0.3):
            return "paused"
        if cooling_air and target is not None:
            # Resume the normal exhaust rate only after the room warms a little.
            if temperature <= target + (0.7 if self.airing_stage == "limited" else 0.5):
                return "limited"
        return "normal"

    def _air(self, data: Inputs, decision: Decision, cold_room: bool) -> None:
        c = self.config
        for key, value, high, clear in (
            ("co2", data.co2, c["co2_high"], c["co2_clear"]),
            ("humidity", data.room_humidity, c["humidity_high"], c["humidity_clear"]),
            ("shower", data.shower_humidity, c["shower_high"], c["shower_clear"]),
        ):
            if value is not None:
                if value >= high:
                    self.air_flags[key] = True
                elif value <= clear:
                    self.air_flags[key] = False
        reasons = decision.ventilation_reasons
        if self.air_flags["co2"]:
            reasons.append("co2")
        if self.air_flags["humidity"]:
            values = (data.temperature, data.room_humidity,
                      data.outdoor_temperature, data.outdoor_humidity)
            if all(v is not None for v in values):
                inside = absolute_humidity(data.temperature, data.room_humidity)
                outside = absolute_humidity(data.outdoor_temperature, data.outdoor_humidity)
                if inside > outside + 0.5:
                    reasons.append("humidity")
                else:
                    decision.exhaust_recommendations.append("humidity_outdoors_not_drier")
            else:
                decision.exhaust_recommendations.append("humidity_check_outdoor_air")
        if self.air_flags["shower"] or data.shower_rising:
            decision.exhaust_recommendations.append("shower_exhaust")
        if data.cooking:
            reasons.append("cooking")
            decision.exhaust_recommendations.append("kitchen_exhaust")
        if (data.temperature is not None and decision.target is not None
                and data.outdoor_temperature is not None
                and data.temperature > decision.target + c["cooling_margin"]
                and data.outdoor_temperature < data.temperature - c["cooling_margin"]):
            reasons.append("free_cooling")
        if data.window is None:
            decision.recommendation = "check_window_sensor"
        elif data.window:
            if reasons:
                decision.recommendation = "keep_window_open"
            elif (any(value is None for value in (data.co2, data.cooking))
                  or "humidity_check_outdoor_air" in decision.exhaust_recommendations
                  or (c.get("room_humidity_entity") and data.room_humidity is None)):
                # Unknown values are not proof that the reason for airing disappeared.
                decision.recommendation = "check_air_quality_before_closing"
            else:
                decision.recommendation = "close_window"
        elif reasons:
            decision.recommendation = "open_window_briefly" if cold_room else "open_window"
        elif decision.exhaust_recommendations:
            decision.recommendation = "check_ventilation"

    def _airing_times(self, data, d):
        if data.window is not True or data.temperature is None:
            return
        c = self.config
        if d.target is not None and data.room_rate is not None and data.room_rate <= -0.01:
            d.temperature_minutes = max(0, ceil((data.temperature - d.target) / -data.room_rate))
        if data.co2 is not None and data.co2_rate is not None and data.co2_rate <= -1:
            d.co2_minutes = max(0, ceil((data.co2 - c["co2_clear"]) / -data.co2_rate))
        required = []
        if "co2" in d.ventilation_reasons:
            required.append(d.co2_minutes)
        if "free_cooling" in d.ventilation_reasons or (d.target and data.temperature > d.target):
            required.append(d.temperature_minutes)
        if (required and None not in required and not data.cooking
                and "humidity" not in d.ventilation_reasons):
            d.airing_minutes = max(required)
        if (d.airing_stage != "paused" and c["airing_lead_minutes"]
                and d.temperature_minutes is not None and d.temperature_minutes <= c["airing_lead_minutes"]
                and d.recommendation != "close_window"):
            unresolved = (any(r != "free_cooling" for r in d.ventilation_reasons)
                          or data.co2 is None or data.cooking is None
                          or (c.get("room_humidity_entity") and data.room_humidity is None)
                          or d.recommendation == "check_air_quality_before_closing"
                          or data.shower_rising or self.air_flags["shower"])
            d.recommendation = "close_soon_air_quality_unresolved" if unresolved else "close_window_soon"

    def _room_falling(self, data, now, mode, target):
        """Compare actual room readings, independent of schedule and PID changes."""
        c = self.config
        samples = self.room_samples
        missing = ((c.get("radiator_temperature_entity") and data.radiator_temperature is None)
                   or (c.get("pipe_temperature_entity") and data.pipe_temperature is None))
        if (mode != "heat" or target is None or data.temperature is None
                or not isfinite(data.temperature) or not missing
                or not c["floor_enabled"] or not c.get("floor_entity")
                or (data.window is True and not c["heat_with_window_open"])):
            samples.clear()
            return False
        # HA reports may be much less frequent than the 30-second watchdog.
        # Historical checkpoints without a report timestamp use the cycle clock.
        stamp = data.temperature_reported if data.temperature_reported is not None else now
        if samples and not 0 <= stamp - samples[-1][0] <= 300:
            samples.clear()
        while samples and stamp - samples[0][0] > 2700:
            samples.pop(0)
        if not samples or stamp - samples[-1][0] >= 60:
            samples.append((stamp, data.temperature))
        # Once started, let the floor arrest the decline without short cycling.
        if self.floor_since is not None:
            return True
        if data.temperature_report_age is not None and data.temperature_report_age > 300:
            return False
        if len(samples) < 4 or samples[-1][0] - samples[0][0] < 600:
            return False
        # Require two readings at each end so one noisy sample cannot trigger heat.
        start = min(samples[0][1], samples[1][1])
        recent = max(samples[-2][1], samples[-1][1], data.temperature)
        return start - recent >= 0.2 - 1e-9

    def _reserve(self, d, error, now, outage, falling):
        c = self.config
        if error <= 0 or (error + 1e-9 < c["floor_deficit"] and self.floor_since is None):
            self.deficit_since = None
            return
        if self.deficit_since is None:
            self.deficit_since = now
        if ((outage or falling) and c["floor_enabled"] and c.get("floor_entity")
                and now - self.deficit_since >= c["floor_delay_minutes"] * 60
                and not self.floor_locked):
            if self.floor_since is None:
                self.floor_since = now
            if now - self.floor_since < c["floor_max_minutes"] * 60:
                d.floor = True
                d.status = "backup_heating"
                d.reason = "confirmed_outage_reserve" if outage else "falling_room_reserve"
            else:
                self.floor_locked = True
                d.reason = "floor_runtime_limit"
        elif not d.radiator and d.status != "blocked":
            d.reason = "reserve_wait_or_disabled"

    def evaluate(self, data: Inputs, now: float, mode: str = "heat",
                 override: float | None = None, *,
                 predicted_temperature: float | None = None) -> Decision:
        c = self.config
        target = self.target(data.period, override)
        if (mode == "heat" and override is None and target is not None
                and data.period == c["pre_sleep_state"] and c["night_ramp_minutes"] > 0
                and data.pre_sleep_minutes is not None and c["night_temperature"] < target):
            fraction = max(0, min(1, data.pre_sleep_minutes / c["night_ramp_minutes"]))
            target = round(target + (c["night_temperature"] - target) * fraction, 1)
        can_preheat = (mode == "heat" and override is None and target is not None
                       and c["learning_enabled"] and c.get("wake_time_entity") and c.get("radiator_entity")
                       and data.period in (c["night_state"], c["pre_wake_state"])
                       and data.window is False and data.heating_available is True
                       and data.temperature is not None and 0 <= (data.temperature_report_age or 0) <= 300
                       and self.floor_since is None
                       and data.wake_at is not None and data.wake_minutes is not None
                       and 0 < data.wake_minutes <= 180 and c["morning_temperature"] > target)
        if not can_preheat or self.preheat_alarm != data.wake_at:
            self.preheat_alarm = None
        if can_preheat and data.warmup_minutes is not None and data.wake_minutes <= data.warmup_minutes:
            self.preheat_alarm = data.wake_at
        if self.preheat_alarm is not None:
            target = c["morning_temperature"]
        d = Decision(target, "idle", "within_band", predicted_temperature=predicted_temperature,
                     preheating=self.preheat_alarm is not None)
        stage = self._airing_stage(data, target)
        self._air(data, d, cold_room=stage == "paused" and data.temperature is not None)
        if (override is None and data.bedtime_forecast is not None and data.window is False
                and (data.temperature_report_age or 0) <= 300
                and data.bedtime_forecast > c["night_temperature"] + c["deadband"]
                and data.outdoor_temperature is not None and data.temperature is not None
                and data.temperature > c["night_temperature"] + c["deadband"]
                and data.outdoor_temperature < data.temperature - c["cooling_margin"]
                and stage != "paused" and target is not None and data.temperature >= target):
            d.ventilation_reasons.append("bedtime_overheat")
            d.recommendation = "open_before_sleep"
        self.airing_stage = d.airing_stage = stage if data.window is True else "normal"
        night = data.period in (c["night_state"], c["pre_sleep_state"], c["pre_wake_state"])
        # Gentle cooling begins at the upper comfort edge; escalation has no timer.
        cold_air = (data.temperature is not None and isfinite(data.temperature)
                    and target is not None and data.outdoor_temperature is not None
                    and isfinite(data.outdoor_temperature)
                    and data.outdoor_temperature < target
                    and data.outdoor_temperature < data.temperature - c["cooling_margin"])
        upper_edge = target + c["deadband"] - 1e-9 if target is not None else None
        # After crossing the lower edge, require a further 0.2 °C to re-arm.
        eligible = (mode != "off" and cold_air and data.window is True
                    and self.target(data.period, None) is not None
                    and data.temperature > c["window_min_temperature"])
        if not eligible or self.air_flags.get("cool_target") != target:
            self.air_flags["cool_rearm"] = False
        elif self.air_flags.get("cool_active") and data.temperature < upper_edge:
            self.air_flags["cool_rearm"] = True
        elif data.temperature >= upper_edge + 0.2:
            self.air_flags["cool_rearm"] = False
        self.air_flags["cool_target"] = target
        gentle_cooling = eligible and data.temperature >= upper_edge and not self.air_flags["cool_rearm"]
        rising = (gentle_cooling and predicted_temperature is not None
                  and isfinite(predicted_temperature)
                  and predicted_temperature > data.temperature)
        if gentle_cooling and c["shower_control_enabled"]:
            d.recommendation = "keep_window_open"
        # Starting the hood can reverse the forecast trend immediately.
        # Keep cooling until the measured temperature drops or a guard applies.
        continuing = gentle_cooling and self.air_flags.get("kitchen_cooling", False)
        if mode != "off" and (rising or continuing) and "free_cooling" not in d.ventilation_reasons:
            d.ventilation_reasons.append("free_cooling")
            d.recommendation = "keep_window_open"
        if mode != "off":
            d.shower_requested = (c["shower_control_enabled"] and data.shower_humidity is not None
                                  and (self.air_flags["shower"] or data.shower_rising))
            d.shower_requested |= c["shower_control_enabled"] and gentle_cooling
            if (c["kitchen_control_enabled"] and data.window is True
                    and data.temperature is not None and data.temperature > c["window_min_temperature"]
                    and data.period is not None and self.target(data.period, None) is not None
                    and (not night or c["kitchen_night_allowed"])
                    and any(reason in d.ventilation_reasons and valid for reason, valid in (
                        ("co2", data.co2 is not None), ("humidity", data.room_humidity is not None),
                        ("cooking", data.cooking is True), ("free_cooling", True)))):
                d.kitchen_airflow_percent = min(c["kitchen_airflow_percent"],
                    c["kitchen_night_airflow_percent"] if night else 100)
        if d.airing_stage == "limited":
            d.kitchen_airflow_percent = min(d.kitchen_airflow_percent, c["airing_airflow_limit"])
        elif d.airing_stage == "paused":
            d.kitchen_airflow_percent = 0
            d.shower_requested = False
            if data.temperature is None or not isfinite(data.temperature):
                d.recommendation = "check_room_temperature"
            elif (d.ventilation_reasons or self.air_flags["shower"] or data.shower_rising
                  or d.recommendation == "check_air_quality_before_closing"):
                d.recommendation = "close_window_cold_air_quality_unresolved"
            else:
                d.recommendation = "close_window_cold"
        self.air_flags["kitchen_cooling"] = (
            d.kitchen_airflow_percent > 0 and "free_cooling" in d.ventilation_reasons)
        self.air_flags["cool_active"] = (self.air_flags["kitchen_cooling"]
                                         or (gentle_cooling and d.shower_requested))
        self._airing_times(data, d)
        if d.shower_requested:
            d.shower_airflow_percent = c["airing_airflow_limit"] if d.airing_stage == "limited" else 100
        falling = self._room_falling(data, now, mode, target)
        if mode == "off":
            d.status, d.reason = "off", "disabled_by_user"
        elif data.temperature is None or not isfinite(data.temperature):
            d.status, d.reason = "blocked", "temperature_unavailable"
        elif target is None:
            d.status, d.reason = "blocked", "unknown_day_period"
        elif data.window is None:
            d.status, d.reason = "blocked", "window_state_unknown"
            # Unknown window still inhibits the radiator, fan and AC.
            if mode == "heat" and self.room_samples:
                self.coast_until = self.coast_target = None
                self.heating = self.cooling = False
                self.fan_ramp = self.fan_taper = None
                self.pid.reset()
                if data.temperature >= target:
                    self.floor_locked = False
                self._reserve(d, target - data.temperature, now, False, falling)
                if not d.floor:
                    self.floor_since = None
                return d
        elif data.window and not (mode == "heat" and c["heat_with_window_open"]):
            d.status, d.reason = "ventilating", "window_open"
        else:
            error = round(target - data.temperature, 9)
            band = c["deadband"]
            if error >= band:
                self.heating = True
            elif error <= 0:
                self.heating = False
            if error <= -band:
                self.cooling = True
            elif error >= 0:
                self.cooling = False
            if c["controller"] in ("pi", "pid"):
                demand = self.pid.update(data.temperature, target, mode, now, c,
                                         freeze_integral=data.window is True)
                self.heating = mode == "heat" and demand > 0 and error > -band
                self.cooling = mode == "cool" and demand > 0 and error < band
                d.demand_percent = round(demand * 100, 1)
                direction = 1 if mode == "heat" else -1
                d.actuator_target = max(target - c["pid_max_offset"], min(
                    target + c["pid_max_offset"],
                    data.temperature + direction * c["pid_max_offset"] * demand))
            else:
                self.pid.reset()
                d.actuator_target = target
                d.demand_percent = 100.0 if (self.heating if mode == "heat" else self.cooling) else 0.0
            # Only coast inside the comfort band. The forecast assumes continuous
            # operation, so cap the credit by measured post-shutdown warming.
            eligible = (c["predictive_heating"] and c["learning_enabled"]
                        and mode == "heat" and data.window is False
                        and data.heating_available is not False and c.get("radiator_entity")
                        and 0 < error < band and self.floor_since is None)
            if self.coast_until is not None:
                if not eligible or self.coast_target != target or now >= self.coast_until:
                    if eligible and self.coast_target == target and c["controller"] == "hysteresis":
                        self.heating = True
                        d.demand_percent = 100.0
                    self.coast_until = self.coast_target = None
            elif (eligible and self.heating and data.radiator_heating is True and data.forecast_ready
                  and predicted_temperature is not None and predicted_temperature >= target
                  and data.residual_rise is not None and data.residual_rise >= error):
                self.coast_until, self.coast_target = now + 600, target
            if self.coast_until is not None:
                self.heating = False
                self.pid.reset()
                d.demand_percent = 0.0
                d.reason = "residual_heat"
            if mode == "heat" and self.heating:
                d.radiator = bool(c.get("radiator_entity")) and data.heating_available is not False
                if d.radiator:
                    d.status, d.reason = "heating", "radiator_priority"
                    compensate = data.window is True and cold_air and error > 0
                    if compensate and c["airing_radiator_boost"]:
                        d.actuator_target = min(target + c["pid_max_offset"],
                                                d.actuator_target + c["airing_radiator_boost"])
                    pipe_mode = c["fan_temperature_source"] == "pipe"
                    needs_heat_confirmation = pipe_mode or bool(c.get("radiator_temperature_entity"))
                    fan_temperature = data.pipe_temperature if pipe_mode else data.radiator_temperature
                    if not c.get("radiator_fan_entity"):
                        d.fan_reason = "not_configured"
                    elif needs_heat_confirmation and data.radiator_heating is not True:
                        d.fan_reason = "radiator_not_heating"
                    elif fan_temperature is None:
                        d.fan_reason = ("pipe_temperature_unavailable" if pipe_mode
                                        else "surface_temperature_unavailable")
                    else:
                        d.fan_reason = "radiator_not_hot"
                    # A hot supply pipe alone is not evidence of an open valve.
                    if (c.get("radiator_fan_entity") and fan_temperature is not None
                            and (not needs_heat_confirmation or data.radiator_heating is True)
                            and fan_temperature > data.temperature + 2):
                        maximum = c["night_fan_percent"] if night else c["max_fan_percent"]
                        d.fan_percent = int(min(maximum, max(20, error * 60)))
                        if c["controller"] in ("pi", "pid"):
                            d.fan_percent = int(min(maximum, max(20, d.demand_percent)))
                        if error > 0 and error + 1e-9 >= band and d.fan_percent:
                            self.fan_taper = None
                            d.fan_percent = self._ramp_fan(data, d, maximum, now, compensate)
                        else:
                            self.fan_ramp = None
                            if maximum and 0 < error < band and data.radiator_fan and data.fan_speed:
                                if self.fan_taper is None or self.fan_taper["target"] != target:
                                    extra = c["airing_fan_boost"] if compensate else 0
                                    self.fan_taper = dict(target=target, speed=min(maximum, data.fan_speed - extra))
                                speed = self.fan_taper["speed"]
                                d.fan_percent = min(maximum, max(20, round(speed * error / band)))
                        if compensate:
                            d.fan_percent = int(min(maximum, d.fan_percent + c["airing_fan_boost"]))
                        d.fan_reason = "requested" if d.fan_percent else "speed_limit_zero"
                outage = data.heating_available is False or not c.get("radiator_entity")
                if not d.preheating:
                    self._reserve(d, error, now, outage, falling)
                else:
                    self.deficit_since = None
            elif mode == "cool" and self.cooling and c.get("ac_entity"):
                d.cooling = True
                d.status, d.reason = "cooling", "above_target"
            if d.status == "idle" and d.reason == "within_band":
                # Idle means no requested actuation, not necessarily comfort.
                if error < -band:
                    d.reason = "above_target"
                elif error > band:
                    d.reason = "below_target"
            if error <= 0:
                self.floor_locked = False
            if not self.heating or mode != "heat":
                self.deficit_since = None
            if not d.floor:
                self.floor_since = None
            if not d.fan_percent:
                self.fan_ramp = self.fan_taper = None
            return d
        self.heating = self.cooling = False
        self.coast_until = self.coast_target = None
        self.fan_ramp = self.fan_taper = None
        self.pid.reset()
        self.deficit_since = self.floor_since = None
        return d
