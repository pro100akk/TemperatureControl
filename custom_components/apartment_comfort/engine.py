"""Deterministic policy, independent of HA. All timestamps are monotonic seconds."""

from dataclasses import dataclass, field
from math import exp, isfinite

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


class Engine:
    def __init__(self, config: dict):
        self.config = DEFAULTS | config
        self.pid = PID()
        self.model = ThermalModel()
        self.heating = False
        self.cooling = False
        self.deficit_since: float | None = None
        self.floor_since: float | None = None
        self.floor_locked = False
        self.fan_ramp = None
        self.airing_stage = "normal"
        self.air_flags = {"co2": False, "humidity": False, "shower": False}

    def _ramp_fan(self, base, maximum, target, now):
        """Raise the minimum request by five points per ten minutes of sustained deficit."""
        ramp = self.fan_ramp
        if (ramp is None or ramp["target"] != target or ramp["maximum"] != maximum
                or not 0 <= now - ramp["last"] <= 300):
            ramp = self.fan_ramp = dict(target=target, maximum=maximum, start=now, base=base, last=now)
        ramp["last"] = now
        minimum = ramp["base"] + 5 * int((now - ramp["start"]) // 600)
        return int(min(maximum, max(base, minimum)))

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
        if self.air_flags["shower"]:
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

    def evaluate(self, data: Inputs, now: float, mode: str = "heat",
                 override: float | None = None, *,
                 predicted_temperature: float | None = None) -> Decision:
        c = self.config
        target = self.target(data.period, override)
        d = Decision(target, "idle", "within_band", predicted_temperature=predicted_temperature)
        stage = self._airing_stage(data, target)
        self._air(data, d, cold_room=stage == "paused" and data.temperature is not None)
        self.airing_stage = d.airing_stage = stage if data.window is True else "normal"
        night = data.period in (c["night_state"], c["pre_sleep_state"], c["pre_wake_state"])
        # Gentle cooling begins at the upper comfort edge; escalation has no timer.
        cold_air = (data.temperature is not None and isfinite(data.temperature)
                    and target is not None and data.outdoor_temperature is not None
                    and isfinite(data.outdoor_temperature)
                    and data.outdoor_temperature < target
                    and data.outdoor_temperature < data.temperature - c["cooling_margin"])
        upper_edge = target + c["deadband"] if target is not None else None
        gentle_cooling = (cold_air and data.window is True
                          and data.temperature > c["window_min_temperature"]
                          and self.target(data.period, None) is not None
                          and data.temperature >= upper_edge)
        rising = (gentle_cooling and predicted_temperature is not None
                  and isfinite(predicted_temperature)
                  and predicted_temperature > data.temperature)
        if mode != "off" and gentle_cooling and c["shower_control_enabled"]:
            d.recommendation = "keep_window_open"
        if mode != "off" and rising and "free_cooling" not in d.ventilation_reasons:
            d.ventilation_reasons.append("free_cooling")
            d.recommendation = "keep_window_open"
        if mode != "off":
            d.shower_requested = c["shower_control_enabled"] and data.shower_humidity is not None and self.air_flags["shower"]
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
            elif (d.ventilation_reasons or self.air_flags["shower"]
                  or d.recommendation == "check_air_quality_before_closing"):
                d.recommendation = "close_window_cold_air_quality_unresolved"
            else:
                d.recommendation = "close_window_cold"
        if d.shower_requested:
            d.shower_airflow_percent = c["airing_airflow_limit"] if d.airing_stage == "limited" else 100
        if mode == "off":
            d.status, d.reason = "off", "disabled_by_user"
        elif data.temperature is None or not isfinite(data.temperature):
            d.status, d.reason = "blocked", "temperature_unavailable"
        elif target is None:
            d.status, d.reason = "blocked", "unknown_day_period"
        elif data.window is None:
            d.status, d.reason = "blocked", "window_state_unknown"
        elif data.window and not (mode == "heat" and c["heat_with_window_open"]):
            d.status, d.reason = "ventilating", "window_open"
        else:
            error = target - data.temperature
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
                            d.fan_percent = self._ramp_fan(d.fan_percent, maximum, target, now)
                        else:
                            self.fan_ramp = None
                        if compensate:
                            d.fan_percent = int(min(maximum, d.fan_percent + c["airing_fan_boost"]))
                        d.fan_reason = "requested" if d.fan_percent else "speed_limit_zero"
                if error >= c["floor_deficit"] or (self.floor_since is not None and error > 0):
                    if self.deficit_since is None:
                        self.deficit_since = now
                    delay_elapsed = now - self.deficit_since >= c["floor_delay_minutes"] * 60
                    # v0.1: only confirmed outage (or no radiator), not speculative insufficiency.
                    reserve_needed = data.heating_available is False or not c.get("radiator_entity")
                    if (reserve_needed and c["floor_enabled"] and c.get("floor_entity")
                            and delay_elapsed and not self.floor_locked):
                        if self.floor_since is None:
                            self.floor_since = now
                        if now - self.floor_since < c["floor_max_minutes"] * 60:
                            d.floor = True
                            d.status, d.reason = "backup_heating", "confirmed_outage_reserve"
                        else:
                            self.floor_locked = True
                            d.reason = "floor_runtime_limit"
                    elif not d.radiator:
                        d.reason = "reserve_wait_or_disabled"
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
                self.fan_ramp = None
            return d
        self.heating = self.cooling = False
        self.fan_ramp = None
        self.pid.reset()
        self.deficit_since = self.floor_since = None
        return d
