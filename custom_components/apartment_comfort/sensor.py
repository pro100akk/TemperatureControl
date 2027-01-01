"""Explainable planned state and ventilation recommendations."""

from dataclasses import asdict

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass

from .entity import ComfortEntity

FORECAST_STATUSES = ["disabled", "room_temperature_unavailable", "outdoor_temperature_unavailable",
                     "operating_state_unknown", "manual_hold", "window_open_or_unknown",
                     "disturbance_active_or_unknown", "learning", "model_error_high",
                     "outdoor_conditions_changed", "ready", "estimated"]
FAN_STATUSES = ["not_configured", "observation", "manual_hold", "no_heat_demand",
                "surface_temperature_unavailable", "radiator_not_hot", "speed_limit_zero",
                "pipe_temperature_unavailable", "radiator_not_heating",
                "waiting_or_blocked", "on", "requested"]
HEALTH = ["normal", "recovering", "unstable", "lost"]


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ComfortSensor(entry.runtime_data, key)
                        for key in ("status", "recommendation", "target", "predicted_temperature",
                                    "demand_percent", "forecast_status", "fan_status",
                                    "daily_comfort", "device_health")])
    entry.runtime_data.prepared_platforms.add("sensor")


class ComfortSensor(ComfortEntity, SensorEntity):
    _unrecorded_attributes = frozenset({
        "thermal_model", "coefficients", "quality", "command_confirmation", "days", "ventilation_efficiency",
    })

    def __init__(self, coordinator, key):
        super().__init__(coordinator, key)
        self.key = key
        self._attr_translation_key = key
        if key in ("target", "predicted_temperature"):
            self._attr_native_unit_of_measurement = "°C"
            self._attr_device_class = SensorDeviceClass.TEMPERATURE
        elif key in ("demand_percent", "daily_comfort"):
            self._attr_native_unit_of_measurement = "%"
            self._attr_icon = "mdi:gauge"
        elif key == "device_health":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = HEALTH
            self._attr_icon = "mdi:access-point-network"
        elif key in ("forecast_status", "fan_status"):
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = FORECAST_STATUSES if key == "forecast_status" else FAN_STATUSES
            self._attr_icon = "mdi:chart-line" if key == "forecast_status" else "mdi:fan"
        elif key == "recommendation":
            self._attr_icon = "mdi:window-open-variant"
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["none", "check_window_sensor", "check_room_temperature",
                                  "close_window", "close_window_cold",
                                  "close_window_cold_air_quality_unresolved", "keep_window_open",
                                  "check_air_quality_before_closing", "open_window_briefly",
                                  "open_window", "check_ventilation", "close_window_soon",
                                  "close_soon_air_quality_unresolved", "open_before_sleep"]
        else:
            self._attr_icon = "mdi:thermostat-auto"
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["observation", "manual_hold", "idle", "off", "blocked",
                                  "ventilating", "heating", "backup_heating", "cooling"]

    @property
    def native_value(self):
        d = self.coordinator.decision
        if not d:
            return None
        if self.key == "daily_comfort":
            daily = self.coordinator.daily
            row = daily.days.get(daily.today)
            return daily.summary(row)["in_band_percent"] if row else None
        if self.key == "device_health":
            return max(self.coordinator.commands.health.values(), key=HEALTH.index, default=None)
        if self.key in ("forecast_status", "fan_status"):
            return getattr(self.coordinator, self.key)
        if self.key == "status":
            if self.coordinator.manual_hold:
                return "manual_hold"
            if not self.coordinator.config["control_enabled"]:
                return "observation"
            if self.coordinator.interlock:
                return "blocked"
        return getattr(d, self.key)

    @property
    def extra_state_attributes(self):
        c = self.coordinator
        if not c.decision:
            return {}
        if self.key == "daily_comfort":
            return c.daily.report() | {"configured_kp": c.config["pid_kp"], "effective_kp": c.engine.config["pid_kp"]}
        if self.key == "device_health":
            return {"devices": dict(c.commands.health)}
        if self.key == "fan_status":
            return {"requested_percent": c.decision.fan_percent,
                    "warming_rate_c_h": c.decision.warming_rate,
                    "radiator_boost_c": c.decision.radiator_boost,
                    "devices": c.fan_details,
                    "temperature_source": c.config["fan_temperature_source"],
                    "pipe_temperature": c.inputs.pipe_temperature,
                    "radiator_heating": c.inputs.radiator_heating,
                    "radiator_heat_source": c.radiator_heat_source,
                    "reason": c.decision.fan_reason,
                    "surface_temperature": c.inputs.radiator_temperature,
                    "required_temperature_above": (c.inputs.temperature + 2
                                                   if c.inputs.temperature is not None else None)}
        if self.key == "recommendation":
            return {"reasons": c.decision.ventilation_reasons,
                    "temperature_minutes": c.decision.temperature_minutes,
                    "co2_minutes": c.decision.co2_minutes,
                    "airing_minutes": c.decision.airing_minutes,
                    "room_rate_c_min": c.inputs.room_rate,
                    "co2_rate_ppm_min": c.inputs.co2_rate,
                    "shower_rising": c.inputs.shower_rising,
                    "ventilation_efficiency": {k: dict(v) for k, v in c.ventilation.efficiency.items()},
                    "bedtime_forecast_c": c.inputs.bedtime_forecast,
                    "bedtime_minutes": c.inputs.bedtime_minutes,
                    "airing_stage": c.decision.airing_stage,
                    "kitchen_airflow_percent": c.decision.kitchen_airflow_percent,
                    "shower_airflow_percent": c.decision.shower_airflow_percent,
                    "exhaust_recommendations": c.decision.exhaust_recommendations}
        if self.key == "status":
            inputs = asdict(c.inputs)
            # Do not cause Recorder writes for each second of report age.
            inputs.pop("temperature_report_age", None)
            inputs.pop("temperature_reported", None)
            return {"decision": asdict(c.decision), "inputs": inputs,
                    "quality": c.quality.snapshot(), "command_confirmation": c.commands.snapshot(),
                    "thermal_model": c.current_model,
                    "residual_rise_c": c.residual.credit,
                    "issues": c.issues, "interlock": c.interlock, "floor_locked": c.engine.floor_locked,
                    "manual_hold": c.manual_hold,
                    "exhaust_holds": sorted(c.exhaust_holds),
                    "radiator_command": c.radiator_command,
                    "radiator_heat_source": c.radiator_heat_source,
                    "pending_notifications": sorted(c.notifications.pending),
                    "forecast_status": c.forecast_status, "fan_status": c.fan_status}
        if self.key in ("predicted_temperature", "forecast_status"):
            return {"horizon_minutes": c.config["forecast_minutes"],
                    "status": c.forecast_status,
                    "samples": c.engine.model.rates.get(c.engine.model.current, {}).get("count", 0),
                    "required_samples": 12,
                    "regime": c.engine.model.current,
                    "assumption": "unchanged_devices_with_weather_temperature_delta",
                    "weather_temperature_delta": c.inputs.weather_temperature_delta,
                    "weather_condition": c.inputs.weather_condition,
                    "coefficients": c.current_model}
        return {"period": c.inputs.period, "temporary": c.override is not None,
                "warmup_minutes": c.inputs.warmup_minutes, "wake_minutes": c.inputs.wake_minutes,
                "preheating": c.decision.preheating}
