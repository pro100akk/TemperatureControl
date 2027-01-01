"""Configuration shared by the UI and control engine (temperatures in Celsius)."""

DOMAIN = "apartment_comfort"
PLATFORMS = ["climate", "sensor"]
PERIODS = ("morning", "day", "evening", "pre_sleep", "night", "pre_wake")
INFLUENCE_DEFAULTS = {
    "background_exchange_per_hour": 0.05,
    "window_exchange_per_hour": 0.3,
    "exhaust_exchange_per_hour": 0.6,
    "shower_exchange_per_hour": 0.18,
    "closed_window_exhaust_factor": 0.0,
    "radiator_degrees_per_hour": 1.0,
    "radiator_fan_degrees_per_hour": 0.0,
    "floor_degrees_per_hour": 0.5,
    "cooling_degrees_per_hour": 1.5,
    "computer_degrees_per_kwh": 0.0,
}
DEFAULTS = {
    **INFLUENCE_DEFAULTS,
    "debug_enabled": False, "debug_max_file_mb": 5, "debug_backup_count": 3,
    "command_confirmation_seconds": 60, "command_failure_threshold": 3,
    "service_timeout_seconds": 30, "predictive_heating": False, "night_ramp_minutes": 0,
    "name": "Apartment Comfort",
    "morning_state": "morning", "day_state": "day", "evening_state": "evening",
    "pre_sleep_state": "pre_sleep", "night_state": "night", "pre_wake_state": "pre_wake",
    "morning_temperature": 22.0, "day_temperature": 22.0,
    "evening_temperature": 22.0, "pre_sleep_temperature": 21.0,
    "night_temperature": 20.5, "pre_wake_temperature": 22.0,
    "control_enabled": False, "floor_enabled": False,
    "heat_with_window_open": False,
    "radiator_compensation": True, "radiator_standby_temperature": 0.0,
    "radiator_hot_delta": 3.0, "radiator_cold_delta": 1.0,
    "notifications_enabled": False, "notification_service": "",
    "notify_errors": True, "notify_heating_outage": True,
    "notification_delay_minutes": 10, "notification_repeat_minutes": 120,
    "notification_cold_outdoor": 5.0, "notification_cold_room": 16.0,
    "fan_temperature_source": "surface",
    "controller": "hysteresis", "learning_enabled": True, "adaptive_kp": False,
    "forecast_minutes": 30, "pid_kp": 0.5, "pid_ki": 0.01, "pid_kd": 0.1,
    "pid_max_offset": 3.0,
    "deadband": 0.3, "floor_deficit": 1.0, "floor_delay_minutes": 30,
    "floor_max_temperature": 27.0, "floor_max_minutes": 60, "ac_min_off_minutes": 5,
    "night_fan_percent": 30, "max_fan_percent": 100,
    "stale_minutes": 120, "co2_high": 1000, "co2_clear": 800,
    "humidity_high": 65, "humidity_clear": 58,
    "kitchen_control_enabled": False, "shower_control_enabled": False,
    "kitchen_night_allowed": False, "kitchen_airflow_percent": 50,
    "kitchen_night_airflow_percent": 25,
    "kitchen_speed_curve": "0:0,25:10,50:35,75:65,100:100",
    "shower_high": 70, "shower_clear": 62,
    "shower_rise": 5, "airing_lead_minutes": 2,
    "cooling_margin": 1.0, "window_min_temperature": 18.0,
    "airing_max_drop": 1.0, "airing_airflow_limit": 20,
    "airing_radiator_boost": 1.0, "airing_fan_boost": 15,
}
SENSOR_FIELDS = {
    "weather_entity": ["weather"],
    "temperature_entity": ["sensor"],
    "period_entity": ["input_select", "select", "sensor"],
    "wake_time_entity": ["sensor", "input_datetime"],
    "bedtime_entity": ["sensor", "input_datetime"],
    "window_entity": ["binary_sensor", "input_boolean"],
    "heating_available_entity": ["binary_sensor", "input_boolean"],
    "presence_entity": ["binary_sensor", "input_boolean"],
    "outdoor_temperature_entity": ["sensor"],
    "pipe_temperature_entity": ["sensor"],
    "radiator_temperature_entity": ["sensor"],
    "room_humidity_entity": ["sensor"],
    "shower_humidity_entity": ["sensor"],
    "outdoor_humidity_entity": ["sensor"],
    "co2_entity": ["sensor"],
    "cooking_entity": ["binary_sensor", "input_boolean"],
    "computer_power_entity": ["sensor"],
    "shower_exhaust_entity": ["fan", "switch", "light"],
    "kitchen_exhaust_entity": ["fan", "switch", "light"],
}
EXHAUST_FIELDS = ("kitchen_exhaust_entity", "shower_exhaust_entity")
ACTUATOR_FIELDS = {
    "radiator_entity": ["climate"], "radiator_fan_entity": ["fan", "switch", "light"],
    "floor_entity": ["climate"], "ac_entity": ["climate"],
}


def entity_ids(config, fields):
    """Flatten selections while accepting legacy single fan configurations."""
    result = []
    for key in fields:
        value = config.get(key)
        if value:
            result.extend([value] if isinstance(value, str) else value)
    return result
