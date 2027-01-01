"""Short windows of independent sensor reports used for ventilation guidance."""

from collections import deque


class Trend:
    def __init__(self):
        self.samples = deque(maxlen=32)

    def update(self, value, stamp, now, span=300):
        points = self.samples
        if value is None or stamp is None or not 0 <= now - stamp <= span:
            points.clear()
            return None
        if points and not 0 <= stamp - points[-1][0] <= span:
            points.clear()
        if not points or stamp - points[-1][0] >= 10:
            points.append((stamp, value))
        while points and stamp - points[0][0] > span:
            points.popleft()
        if len(points) < 3 or points[-1][0] - points[0][0] < 60:
            return None
        center = sum(t for t, _ in points) / len(points)
        mean = sum(v for _, v in points) / len(points)
        slope = sum((t - center) * (v - mean) for t, v in points)
        return round(60 * slope / sum((t - center) ** 2 for t, _ in points), 4)


class VentilationTrends:
    def __init__(self):
        self.room = Trend()
        self.co2 = Trend()
        self.shower = Trend()
        self.rise_until = 0
        self.flow = None
        self.flow_since = None
        self.baseline = None
        self.efficiency = {}
        self.opened = None

    def observe(self, data, now, co2_stamp, shower_stamp, config):
        data.room_rate = data.co2_rate = None
        rise = self.shower.update(data.shower_humidity, shower_stamp, now, 180)
        threshold = config["shower_rise"]
        if (not threshold or data.shower_humidity is None or shower_stamp is None
                or not 0 <= now - shower_stamp <= 300):
            self.rise_until = 0
        elif rise is not None and rise > 0 and data.shower_humidity - self.shower.samples[0][1] >= threshold:
            self.rise_until = shower_stamp + 300
        data.shower_rising = now < self.rise_until
        if data.window is not True:
            self.opened = self.flow = self.baseline = None
            self.room.samples.clear()
            self.co2.samples.clear()
            return
        if self.opened is None:
            self.opened = now
        if data.temperature_reported is not None and data.temperature_reported >= self.opened:
            data.room_rate = self.room.update(data.temperature, data.temperature_reported, now)
        unknown = any(config.get(key) and value is None for key, value in (
            ("kitchen_exhaust_entity", data.kitchen_airflow), ("shower_exhaust_entity", data.shower_airflow)))
        flow = (round((data.kitchen_airflow or 0) / 10), round((data.shower_airflow or 0) / 10))
        if unknown or self.flow != flow:
            self.flow = None if unknown else flow
            self.baseline = None
            self.co2.samples.clear()
            self.flow_since = now
        if unknown or co2_stamp is None or co2_stamp < self.flow_since:
            self.baseline = None
            return
        data.co2_rate = self.co2.update(data.co2, co2_stamp, now)
        if data.co2 is None or not 0 <= now - co2_stamp <= 300:
            self.baseline = None
            return
        if self.baseline is None:
            self.baseline = (co2_stamp, data.co2)
        elapsed = co2_stamp - self.baseline[0]
        if elapsed < 180:
            return
        if elapsed <= 300 and data.co2_rate is not None:
            key = f"kitchen_{flow[0]*10}_shower_{flow[1]*10}"
            row = self.efficiency.setdefault(key, {"samples": 0, "drop_ppm_min": 0})
            row["samples"] += 1
            drop = (self.baseline[1] - data.co2) * 60 / elapsed
            row["drop_ppm_min"] = round(row["drop_ppm_min"] + (drop - row["drop_ppm_min"]) / row["samples"], 2)
        self.baseline = (co2_stamp, data.co2)
