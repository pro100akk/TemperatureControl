"""Calibrated command/airflow mapping; airflow is not electrical power."""

from functools import lru_cache
from math import isfinite


def supported_percentage(requested, maximum, step, previous=None, *, round_up=False):
    """Choose an available HA fan speed under the cap, with a 5-point deadband."""
    if requested <= 0 or maximum <= 0:
        return 0
    valid_step = isinstance(step, (int, float)) and isfinite(step) and 1 <= step <= 100
    count = round(100 / step) if valid_step else 100
    levels = [i * 100 // count for i in range(1, count + 1) if i * 100 // count <= maximum]
    if not levels:
        return 0
    if round_up:
        return next((level for level in levels if level >= requested), levels[-1])
    chosen = min(levels, key=lambda value: abs(value - requested))
    if previous in levels:
        # A one-point change around the midpoint must not alternate two coarse speeds.
        if abs(chosen - previous) < 5 or abs(requested - previous) < abs(requested - chosen) + 5:
            return int(previous)
    return chosen


@lru_cache(maxsize=32)
def speed_curve(value):
    points = [tuple(float(v.strip()) for v in item.split(":")) for item in value.split(",")]
    if (len(points) < 2 or any(len(p) != 2 for p in points)
            or points[0] != (0, 0) or points[-1] != (100, 100)
            or any(not 0 <= v <= 100 for p in points for v in p)
            or any(a[0] >= b[0] or a[1] >= b[1] for a, b in zip(points, points[1:]))):
        raise ValueError("Expected increasing command:airflow points from 0:0 to 100:100")
    return tuple(points)


def interpolate(value, points, inverse=False):
    if inverse:
        points = [(y, x) for x, y in points]
    value = max(0, min(100, value))
    for (x, y), (xx, yy) in zip(points, points[1:]):
        if value <= xx:
            return y + (yy - y) * (value - x) / (xx - x)
    return 100.0
