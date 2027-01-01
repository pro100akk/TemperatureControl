"""Bounded empirical thermal learning and a time-based PI/PID controller.

Thermal coefficients are observed net temperature rates, not appliance power.
No experiments or actuator commands are performed by the learner.
"""

from math import ceil, isfinite
from statistics import median


class ThermalModel:
    """Learn separate rates for stable, confirmed appliance operating states."""

    def __init__(self):
        self.rates = {}
        self.revision = 0
        self.sample = None
        self.current = None
        self.last_report = None

    def restore(self, saved):
        if not isinstance(saved, dict):
            return
        for key, row in saved.items():
            if not isinstance(key, str) or len(key) > 250:
                continue
            if (isinstance(row, dict) and all(
                    isinstance(row.get(k), (int, float)) and isfinite(row[k])
                    for k in ("rate", "count", "mae", "outdoor"))
                    and abs(row["rate"]) <= 6 and 0 <= row["mae"] <= 12
                    and 1 <= row["count"] <= 100000 and -60 <= row["outdoor"] <= 60):
                self.rates[key] = dict(row)

    def observe(self, temperature, outdoor, regime, now, enabled=True, *, reported=None, age=None):
        valid = (enabled and regime is not None and temperature is not None
                 and outdoor is not None and isfinite(temperature) and isfinite(outdoor))
        if age is not None and not 0 <= age <= 300:
            valid = False
        self.current = regime if valid else None
        if self.sample and regime != self.sample[3]:
            self.sample = None
        if not valid:
            self.sample = None
            if reported is not None:
                self.last_report = reported
            return
        if reported is not None:
            # A watchdog tick or a change to another entity is not a measurement.
            if self.last_report == reported:
                return
            self.last_report = now = reported
        previous = self.sample
        if previous is None:
            self.sample = (now, temperature, outdoor, regime)
            return
        then, old_temp, old_outdoor, old_regime = previous
        elapsed = now - then
        if regime != old_regime or elapsed <= 0 or elapsed > 900 or abs(outdoor - old_outdoor) > 2:
            self.sample = (now, temperature, outdoor, regime)
            return
        if elapsed < 300:
            return
        self.sample = (now, temperature, outdoor, regime)
        rate = (temperature - old_temp) * 3600 / elapsed
        if abs(rate) > 6:  # Sensor jumps and rapid disturbances are not training data.
            self.current = None
            return
        row = self.rates.get(regime)
        self.revision += 1
        if row is None or abs(old_outdoor - row["outdoor"]) > 3:
            self.rates[regime] = dict(rate=rate, count=1, mae=0.0, outdoor=old_outdoor)
            return
        # Error is measured against the previous coefficient, before learning.
        alpha = 0.15
        row["mae"] = (1 - alpha) * row["mae"] + alpha * abs(rate - row["rate"])
        row["rate"] += alpha * (rate - row["rate"])
        row["outdoor"] += alpha * (old_outdoor - row["outdoor"])
        row["count"] = min(100000, row["count"] + 1)

    def forecast_status(self, temperature, outdoor):
        if temperature is None:
            return "room_temperature_unavailable"
        if outdoor is None:
            return "outdoor_temperature_unavailable"
        if self.current is None:
            return "operating_state_unknown"
        row = self.rates.get(self.current)
        if row is None or row["count"] < 12:
            return "learning"
        if row["mae"] > 1.5:
            return "model_error_high"
        if abs(outdoor - row["outdoor"]) > 3:
            return "outdoor_conditions_changed"
        return "ready"

    def forecast(self, temperature, outdoor, minutes):
        if self.forecast_status(temperature, outdoor) != "ready":
            return None
        row = self.rates[self.current]
        return round(temperature + row["rate"] * minutes / 60, 2)

    def warmup_minutes(self, data, config):
        """Use comparable radiator-only intervals, excluding concurrent heat sources."""
        if (not config["learning_enabled"] or data.outdoor_temperature is None
                or data.temperature is None or (data.temperature_report_age or 0) > 300):
            return None
        rates = []
        for key, row in self.rates.items():
            parts = key.split("|")
            if parts[0] not in ("radiator", "radiator_fan"):
                continue
            if any(k in parts for k in ("w=True", "s=True", "cook=True")):
                continue
            if any(p.startswith("k=") and p != "k=0" for p in parts):
                continue
            limit = config["night_fan_percent"]
            if parts[0] == "radiator_fan" and (not limit or ("speed=high" in parts and limit <= 66)
                                              or ("speed=medium" in parts and limit <= 33)):
                continue
            if (row["count"] >= 12 and row["mae"] <= 1.5 and row["rate"] > 0
                    and abs(row["outdoor"] - data.outdoor_temperature) <= 3):
                rates.append(row["rate"])
        if not rates:
            return None
        deficit = max(0, config["morning_temperature"] - data.temperature)
        return ceil(60 * deficit / median(rates))

    def estimate(self, data, minutes, config):
        """Always estimate with a room reading; mark untrained assumptions explicitly."""
        temperature, outdoor = data.temperature, data.outdoor_temperature
        if temperature is None or not isfinite(temperature):
            return None, "room_temperature_unavailable"
        hours = minutes / 60
        exchange = config["background_exchange_per_hour"]
        if data.window is True:
            exchange += config["window_exchange_per_hour"]
        ventilation = config["exhaust_exchange_per_hour"] * (data.kitchen_airflow or 0) / 100
        if data.shower_exhaust:
            fraction = data.shower_airflow / 100 if data.shower_airflow is not None else 1
            ventilation += config["shower_exchange_per_hour"] * fraction
        exchange += ventilation * (1 if data.window is True else config["closed_window_exhaust_factor"])
        learned = self.forecast(temperature, outdoor, minutes) if config["learning_enabled"] else None
        if learned is not None:
            return round(learned + exchange * data.weather_temperature_delta * hours / 2, 2), "ready"
        row = self.rates.get(self.current, {}) if config["learning_enabled"] else {}
        rate = row.get("rate") if row.get("mae", 0) <= 1.5 and outdoor is not None and abs(
            outdoor - row.get("outdoor", outdoor)) <= 3 else None
        if rate is None:
            rate = exchange * (outdoor - temperature) if outdoor is not None else 0
            if data.radiator_heating:
                rate += config["radiator_degrees_per_hour"]
                if data.radiator_fan:
                    rate += config["radiator_fan_degrees_per_hour"]
            if data.floor_heating:
                rate += config["floor_degrees_per_hour"]
            if data.ac_cooling:
                rate -= config["cooling_degrees_per_hour"]
            if data.computer_power is not None:
                rate += max(0, data.computer_power) / 1000 * config["computer_degrees_per_kwh"]
        rate += exchange * data.weather_temperature_delta / 2
        return round(temperature + max(-12, min(12, rate)) * hours, 2), "estimated"


class ResidualHeat:
    """Track the peak rise in the ten minutes following a confirmed valve stop."""

    def __init__(self):
        self.rises = []
        self.sample = None

    def restore(self, rows):
        if isinstance(rows, list):
            self.rises = [v for v in rows[-12:] if type(v) in (float, int) and 0 <= v <= 1]

    def start(self, data, now):
        if data.radiator_heating is True and data.temperature is not None:
            self.sample = (now, data.temperature, data.temperature, data.temperature_reported, 0)

    def observe(self, data, now, valid):
        if self.sample is None:
            return
        started, base, peak, stamp, count = self.sample
        if (not valid or data.temperature is None or data.window is not False
                or data.cooking or data.shower_exhaust or data.kitchen_exhaust
                or data.floor_heating or data.ac_cooling or not 0 <= now - started <= 720):
            self.sample = None
            return
        if data.temperature_reported != stamp:
            count += 1
            peak = max(peak, data.temperature)
            stamp = data.temperature_reported
        if now - started < 600:
            self.sample = (started, base, peak, stamp, count)
            return
        self.sample = None
        if count >= 2 and peak - base <= 1:
            self.rises = (self.rises + [round(peak - base, 3)])[-12:]

    @property
    def credit(self):
        # A low quartile limits the effect of unusually warm days.
        return sorted(self.rises)[len(self.rises) // 4] if len(self.rises) >= 3 else None


class PID:
    """Output 0..1; gains use error in °C and elapsed time in minutes."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.integral = 0.0
        self.integral_frozen = False
        self.previous = None
        self.derivative = 0.0
        self.context = None
        self.output = 0.0

    def update(self, temperature, target, mode, now, config, *, freeze_integral=False):
        context = (mode, target, config["controller"])
        if self.context != context:
            self.reset()
            self.context = context
        direction = 1 if mode == "heat" else -1
        error = direction * (target - temperature)
        dt = 0.0
        if self.previous is not None:
            dt = (now - self.previous[0]) / 60
            if dt <= 0:
                self.integral_frozen |= freeze_integral
                return self.output
            if dt > 5:
                self.reset()
                self.context = context
                dt = 0.0
            else:
                # Derivative on measurement avoids a setpoint kick; one-minute filter.
                slope = -direction * (temperature - self.previous[1]) / dt
                self.derivative += dt / (1 + dt) * (slope - self.derivative)
        self.previous = (now, temperature)
        p = config["pid_kp"] * error
        d = config["pid_kd"] * self.derivative if config["controller"] == "pid" else 0
        proposed = max(0.0, min(1.0, self.integral + config["pid_ki"] * error * dt))
        raw = p + proposed + d
        # Conditional integration: never accumulate into output saturation.
        if (not freeze_integral and not self.integral_frozen and
                (0 <= raw <= 1 or (raw > 1 and error < 0) or (raw < 0 and error > 0))):
            self.integral = proposed
        self.integral_frozen = freeze_integral
        self.output = max(0.0, min(1.0, p + self.integral + d))
        return self.output
