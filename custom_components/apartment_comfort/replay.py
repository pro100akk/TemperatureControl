"""Replay isolated policy decisions from versioned checkpoints, without HA."""

from dataclasses import asdict

from .engine import Engine, Inputs

ENGINE_FIELDS = ("heating", "cooling", "deficit_since", "floor_since", "floor_locked", "air_flags")
PID_FIELDS = ("integral", "previous", "derivative", "output", "context")


def checkpoint(engine, now, predicted):
    return {
        "version": 1, "now": now, "predicted": predicted,
        "config": {k: list(v) if isinstance(v, list) else v for k, v in engine.config.items()
                   if k not in ("name", "notification_service")},
        "engine": {k: dict(v) if isinstance(v, dict) else v
                   for k in (*ENGINE_FIELDS, "fan_ramp", "airing_stage", "coast_until", "coast_target",
                             "preheat_alarm", "fan_taper")
                   for v in (getattr(engine, k),)}
                  | {"room_samples": list(engine.room_samples)},
        "pid": {k: getattr(engine.pid, k) for k in (*PID_FIELDS, "integral_frozen")},
    }


def replay_cycle(data, config_overrides=None):
    """Evaluate a recorded input with its pre-decision state; never actuate."""
    saved = data["replay"]
    if saved["version"] != 1:
        raise ValueError("Unsupported replay checkpoint version")
    engine = Engine(saved["config"] | (config_overrides or {}))
    engine.room_samples = list(saved["engine"].get("room_samples", ()))
    engine.coast_until = saved["engine"].get("coast_until")
    engine.coast_target = saved["engine"].get("coast_target")
    engine.preheat_alarm = saved["engine"].get("preheat_alarm")
    engine.fan_taper = saved["engine"].get("fan_taper")
    engine.airing_stage = saved["engine"].get("airing_stage", "normal")
    engine.pid.integral_frozen = saved["pid"].get("integral_frozen", False)
    if saved["engine"].get("fan_ramp") is not None:
        engine.fan_ramp = dict(saved["engine"]["fan_ramp"])
    for key in ENGINE_FIELDS:
        value = saved["engine"][key]
        setattr(engine, key, dict(value) if isinstance(value, dict) else value)
    for key in PID_FIELDS:
        value = saved["pid"][key]
        if key in ("previous", "context") and value is not None:
            value = tuple(value)
        setattr(engine.pid, key, value)
    result = asdict(engine.evaluate(Inputs(**data["inputs"]), saved["now"], data["mode"],
                                   data.get("override"), predicted_temperature=saved["predicted"]))
    differences = {key: {"recorded": data["decision"].get(key), "replayed": value}
                   for key, value in result.items()
                   if (key in data["decision"] or key not in (
                       "airing_stage", "shower_airflow_percent", "radiator_boost", "warming_rate",
                       "preheating", "temperature_minutes", "co2_minutes", "airing_minutes"))
                   and data["decision"].get(key) != value}
    return {"decision": result, "differences": differences}
