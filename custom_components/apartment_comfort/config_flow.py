"""UI-only configuration and reconfiguration."""

from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

import probatio

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, selector

from .const import ACTUATOR_FIELDS, DEFAULTS, DOMAIN, PERIODS, SENSOR_FIELDS, EXHAUST_FIELDS, entity_ids
from .ventilation import speed_curve
from .notifications import valid_notification_service

POLICY_RANGES = {
    "service_timeout_seconds": (5, 120, 1), "night_ramp_minutes": (0, 180, 5),
    "command_confirmation_seconds": (10, 300, 5), "command_failure_threshold": (1, 10, 1),
    "radiator_hot_delta": (0.5, 20, 0.1), "radiator_cold_delta": (0, 10, 0.1),
    "radiator_standby_temperature": (0, 10, 0.5),
    "kitchen_airflow_percent": (1, 100, 1),
    "kitchen_night_airflow_percent": (0, 100, 1),
    "background_exchange_per_hour": (0, 3, 0.01),
    "shower_exchange_per_hour": (0, 5, 0.01),
    "closed_window_exhaust_factor": (0, 1, 0.05),
    "radiator_degrees_per_hour": (0, 6, 0.05),
    "radiator_fan_degrees_per_hour": (0, 6, 0.05),
    "floor_degrees_per_hour": (0, 6, 0.05),
    "cooling_degrees_per_hour": (0, 6, 0.05),
    "computer_degrees_per_kwh": (0, 6, 0.05),
    "window_exchange_per_hour": (0, 3, 0.05),
    "exhaust_exchange_per_hour": (0, 5, 0.05),
    "forecast_minutes": (5, 60, 5), "pid_kp": (0, 5, 0.01),
    "pid_ki": (0, 0.5, 0.001), "pid_kd": (0, 5, 0.01),
    "pid_max_offset": (0.5, 5, 0.1),
    "deadband": (0.1, 2, 0.1), "floor_deficit": (0.5, 5, 0.1),
    "floor_max_temperature": (16, 35, 0.5),
    "floor_delay_minutes": (5, 180, 1), "floor_max_minutes": (5, 180, 1),
    "ac_min_off_minutes": (5, 30, 1), "night_fan_percent": (0, 100, 1),
    "max_fan_percent": (0, 100, 1), "stale_minutes": (5, 1440, 1),
    "co2_high": (600, 3000, 10), "co2_clear": (400, 2000, 10),
    "humidity_high": (40, 90, 1), "humidity_clear": (30, 85, 1),
    "shower_high": (45, 95, 1), "shower_clear": (35, 90, 1),
    "shower_rise": (0, 20, 1), "airing_lead_minutes": (0, 10, 1),
    "cooling_margin": (0.5, 5, 0.1), "window_min_temperature": (12, 24, 0.5),
    "airing_max_drop": (0.3, 3, 0.1), "airing_airflow_limit": (10, 100, 5),
    "airing_radiator_boost": (0, 3, 0.1), "airing_fan_boost": (0, 40, 1),
}

NOTIFICATION_RANGES = {
    "notification_delay_minutes": (1, 120, 1),
    "notification_repeat_minutes": (15, 1440, 1),
    "notification_cold_outdoor": (-40, 20, 0.5),
    "notification_cold_room": (5, 22, 0.5),
}


def schema_for(step, values):
    fields = {}
    if step == "debug":
        fields[probatio.Required("debug_enabled", default=values["debug_enabled"])] = selector.BooleanSelector()
        for key, low, high in (("debug_max_file_mb", 1, 50), ("debug_backup_count", 1, 10)):
            fields[probatio.Required(key, default=values[key])] = selector.NumberSelector(
                {"min": low, "max": high, "step": 1, "mode": "box"})
    if step == "notifications":
        for key in ("notifications_enabled", "notify_errors", "notify_heating_outage"):
            fields[probatio.Required(key, default=values[key])] = selector.BooleanSelector()
        fields[probatio.Required("notification_service", default=values["notification_service"])] = selector.TextSelector()
        for key, (low, high, increment) in NOTIFICATION_RANGES.items():
            fields[probatio.Required(key, default=values[key])] = selector.NumberSelector(
                {"min": low, "max": high, "step": increment, "mode": "box"})
    if step == "user":
        fields[probatio.Required("name", default=values["name"])] = selector.TextSelector()
        entities = SENSOR_FIELDS
    elif step == "devices":
        entities = ACTUATOR_FIELDS
    else:
        entities = {}
    for key, domains in entities.items():
        if key in ("temperature_entity", "period_entity"):
            marker = probatio.Required(key, description={"suggested_value": values.get(key)})
        else:
            marker = probatio.Optional(key, description={"suggested_value": values.get(key)})
        if key == "radiator_fan_entity":
            marker = probatio.Optional(key, description={"suggested_value": entity_ids(values, (key,))})
        fields[marker] = selector.EntitySelector({"domain": domains, **({"multiple": True} if key == "radiator_fan_entity" else {})})
    if step == "periods":
        for period in PERIODS:
            for suffix in ("state", "temperature"):
                key = f"{period}_{suffix}"
                fields[probatio.Required(key, default=values[key])] = (
                    selector.TextSelector() if suffix == "state" else
                    selector.NumberSelector({"min": 16, "max": 28, "step": 0.1, "mode": "box", "unit_of_measurement": "°C"})
                )
    if step == "policy":
        fields[probatio.Required("kitchen_speed_curve", default=values["kitchen_speed_curve"])] = selector.TextSelector()
        fields[probatio.Required("fan_temperature_source", default=values["fan_temperature_source"])] = selector.SelectSelector(
            {"options": ["surface", "pipe"], "mode": "dropdown", "translation_key": "fan_temperature_source"})
        fields[probatio.Required("controller", default=values["controller"])] = selector.SelectSelector(
            {"options": ["hysteresis", "pi", "pid"], "mode": "dropdown"})
        for key in ("control_enabled", "floor_enabled", "learning_enabled", "predictive_heating",
                    "heat_with_window_open", "radiator_compensation", "adaptive_kp",
                    "kitchen_control_enabled", "shower_control_enabled", "kitchen_night_allowed"):
            fields[probatio.Required(key, default=values[key])] = selector.BooleanSelector()
        for key, (low, high, increment) in POLICY_RANGES.items():
            fields[probatio.Required(key, default=values[key])] = selector.NumberSelector(
                {"min": low, "max": high, "step": increment, "mode": "box"}
            )
    return probatio.Schema(fields)


class FlowMixin:
    """Share the same editable wizard between initial setup and options."""

    _values = None

    async def _step(self, step, user_input):
        if self._values is None:
            existing = (dict(self.config_entry.options or self.config_entry.data)
                        if isinstance(self, config_entries.OptionsFlow) else {})
            self._values = DEFAULTS | existing
        errors = {}
        if user_input is not None:
            if step in ("user", "devices"):
                keys = SENSOR_FIELDS if step == "user" else ACTUATOR_FIELDS
                for key in keys:
                    self._values.pop(key, None)
            self._values.update(user_input)
            if step == "periods":
                states = [user_input[f"{p}_state"].strip() for p in PERIODS]
                if not all(states) or len(set(states)) != len(PERIODS):
                    errors["base"] = "unique_periods"
                else:
                    self._values.update({f"{p}_state": value for p, value in zip(PERIODS, states)})
            if step in ("user", "devices"):
                ids = entity_ids(self._values, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS))
                if len(ids) != len(set(ids)):
                    errors["base"] = "duplicate_devices"
                registry = er.async_get(self.hass)
                if any((registered := registry.async_get(e)) and registered.platform == DOMAIN for e in ids):
                    errors["base"] = "self_reference"
                if isinstance(self, config_entries.OptionsFlow) and any(
                    (registered := registry.async_get(e)) and registered.platform == DOMAIN
                    and registered.config_entry_id == self.config_entry.entry_id
                    for e in entity_ids(self._values, SENSOR_FIELDS)
                ):
                    errors["base"] = "self_reference"
                for entry in self.hass.config_entries.async_entries(DOMAIN):
                    if isinstance(self, config_entries.OptionsFlow) and entry.entry_id == self.config_entry.entry_id:
                        continue
                    other = dict(entry.options or entry.data)
                    if set(ids) & set(entity_ids(other, (*ACTUATOR_FIELDS, *EXHAUST_FIELDS))):
                        errors["base"] = "device_in_use"
            if step == "policy":
                if self._values["radiator_cold_delta"] >= self._values["radiator_hot_delta"]:
                    errors["base"] = "invalid_thresholds"
                try:
                    speed_curve(self._values["kitchen_speed_curve"])
                except (ValueError, TypeError):
                    errors["base"] = "invalid_speed_curve"
                if self._values["fan_temperature_source"] not in ("surface", "pipe"):
                    errors["base"] = "invalid_fan_source"
                if self._values["controller"] not in ("hysteresis", "pi", "pid"):
                    errors["base"] = "invalid_controller"
                for high, clear in (("co2_high", "co2_clear"), ("humidity_high", "humidity_clear"), ("shower_high", "shower_clear")):
                    if user_input[clear] >= user_input[high]:
                        errors["base"] = "invalid_thresholds"
            if step == "notifications":
                self._values["notification_service"] = self._values["notification_service"].strip()
                if self._values["notifications_enabled"] and not valid_notification_service(self._values["notification_service"]):
                    errors["base"] = "invalid_notification_service"
            if not errors:
                if isinstance(self, config_entries.OptionsFlow) or step == "debug":
                    return self.async_create_entry(title=self._values["name"], data=self._values)
                next_step = {"user": "devices", "devices": "periods", "periods": "policy", "policy": "notifications", "notifications": "debug"}[step]
                return await self._step(next_step, None)
        return self.async_show_form(step_id=step, data_schema=schema_for(step, self._values), errors=errors)

    async def async_step_user(self, user_input=None):
        return await self._step("user", user_input)

    async def async_step_devices(self, user_input=None):
        return await self._step("devices", user_input)

    async def async_step_periods(self, user_input=None):
        return await self._step("periods", user_input)

    async def async_step_policy(self, user_input=None):
        return await self._step("policy", user_input)

    async def async_step_notifications(self, user_input=None):
        return await self._step("notifications", user_input)

    async def async_step_debug(self, user_input=None):
        return await self._step("debug", user_input)


class ComfortConfigFlow(FlowMixin, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ComfortOptionsFlow()


class ComfortOptionsFlow(FlowMixin, config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init", menu_options=["user", "devices", "periods", "policy", "notifications", "debug", "export"]
        )

    async def async_step_export(self, user_input=None):
        zone = ZoneInfo(self.hass.config.time_zone)
        now = datetime.now(zone).replace(microsecond=0)
        # HA's datetime selector splits on a SPACE, not the ISO "T" separator.
        # Supplying "T" puts the entire timestamp into its date-only field.
        defaults = {"start": (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
                    "end": now.strftime("%Y-%m-%d %H:%M:%S"), "anonymize": True}
        values = dict(defaults)
        errors = {}
        if user_input is not None:
            values.update(user_input)
            times = []
            for key in ("start", "end"):
                try:
                    stamp = datetime.fromisoformat(values[key].replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=zone)
                    times.append(stamp.astimezone(timezone.utc))
                    values[key] = stamp.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
                except (ValueError, TypeError, AttributeError):
                    # Recover the form even if an old UI sent date + two times.
                    values[key] = defaults[key]
                    errors["base"] = "invalid_export_range"
            if not errors and times[0] > times[1]:
                errors["base"] = "invalid_export_range"
            if not errors:
                coordinator = getattr(self.config_entry, "runtime_data", None)
                if coordinator is None or not coordinator.active:
                    errors["base"] = "export_not_loaded"
                else:
                    from .export import setup_downloads

                    self._export_link = setup_downloads(self.hass).create_link(
                        self.config_entry.entry_id, *times, values["anonymize"])
                    return await self.async_step_export_ready()
        return self.async_show_form(
            step_id="export", errors=errors, description_placeholders={"timezone": str(zone)},
            data_schema=probatio.Schema({
                probatio.Required("start", default=values["start"]): selector.DateTimeSelector(),
                probatio.Required("end", default=values["end"]): selector.DateTimeSelector(),
                probatio.Required("anonymize", default=values["anonymize"]): selector.BooleanSelector(),
            }))

    async def async_step_export_ready(self, user_input=None):
        if user_input is not None:
            return self.async_abort(reason="export_closed")
        return self.async_show_form(step_id="export_ready", data_schema=probatio.Schema({}),
                                    description_placeholders={
                                        # ICU parses translation templates before substituting
                                        # values. Keep HTML attributes out of the template.
                                        "download_open": f'<a href="{escape(self._export_link, quote=True)}" target="_blank">',
                                        "download_close": "</a>",
                                    })
