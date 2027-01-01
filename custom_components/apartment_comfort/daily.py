"""Bounded local-calendar statistics, independent of debug log retention."""

from datetime import date, timedelta

from .monitoring import number

FIELDS = ("seconds", "absolute", "over", "under", "floor", "forecast_error", "forecasts", "failures",
          "confirmed_deficit")


class DailyReports:
    def __init__(self):
        self.days = {}
        self.previous = None
        self.totals = (0, 0, 0)
        self.revision = 0
        self.today = None

    def restore(self, rows):
        if not isinstance(rows, dict):
            return
        for key in sorted(k for k in rows if isinstance(k, str))[-8:]:
            try:
                date.fromisoformat(key)
            except ValueError:
                continue
            row = rows[key]
            if isinstance(row, dict) and all(number(row.get(k)) and row[k] >= 0 for k in FIELDS):
                self.days[key] = {k: row[k] for k in FIELDS}

    def heating_kp(self, day, config):
        """One bounded, reversible correction. Never compound or edit user settings."""
        base = config["pid_kp"]
        if not config["adaptive_kp"] or config["controller"] not in ("pi", "pid"):
            return base
        for offset in (1, 2):
            row = self.days.get((day - timedelta(days=offset)).isoformat())
            if (not row or row["seconds"] < 4 * 3600 or row["failures"]
                    or row["over"] > row["seconds"] * 0.05
                    or row["confirmed_deficit"] < row["seconds"] * 0.2):
                return base
        return min(5.0, round(base * 1.05, 5))

    def observe(self, now, local, data, target, band, active, quality, commands, *, tuning=False):
        day = local.date()
        key = day.isoformat()
        if self.today != key:
            self.today = key
            oldest = (day - timedelta(days=7)).isoformat()
            self.days = {k: v for k, v in self.days.items() if oldest <= k <= key}
        row = self.days.setdefault(key, dict.fromkeys(FIELDS, 0))
        failures = sum(s["timeouts"] + s["service_errors"] for s in commands.stats.values())
        totals = (quality.forecast_count, quality.forecast_error, failures)
        for field, value, old in zip(("forecasts", "forecast_error", "failures"), totals, self.totals):
            row[field] += max(0, value - old)
        self.totals = totals
        valid = (active and number(target) and number(data.temperature)
                 and 0 <= (data.temperature_report_age or 0) <= 300)
        if self.previous:
            then, prev_day, old_target, error, old_band, floor, was_tuning = self.previous
            dt = now - then
            if 0 < dt <= 120 and prev_day in self.days:
                today_seconds = dt if prev_day == key else min(dt, local.hour * 3600 + local.minute * 60
                                                               + local.second + local.microsecond / 1e6)
                for dest, seconds in ((self.days[prev_day], dt - today_seconds), (row, today_seconds)):
                    if floor:
                        dest["floor"] += seconds
                    if valid and old_target == target and error is not None:
                        dest["seconds"] += seconds
                        dest["absolute"] += abs(error) * seconds
                        dest["over"] += seconds if error > old_band else 0
                        dest["under"] += seconds if error < -old_band else 0
                        if was_tuning and tuning and error < -old_band:
                            dest["confirmed_deficit"] += seconds
        self.previous = (now, key, target, round(data.temperature - target, 9) if valid else None,
                         band, data.floor_heating is True, tuning)
        self.revision += 1

    def snapshot(self):
        return {key: dict(row) for key, row in self.days.items()}

    @staticmethod
    def summary(row):
        seconds = row["seconds"]
        n = row["forecasts"]
        return {
            "observed_minutes": round(seconds / 60, 1),
            "in_band_percent": round(100 * (1 - (row["over"] + row["under"]) / seconds), 1) if seconds else None,
            "mae_c": round(row["absolute"] / seconds, 3) if seconds else None,
            "overheat_minutes": round(row["over"] / 60, 1),
            "underheat_minutes": round(row["under"] / 60, 1),
            "confirmed_deficit_minutes": round(row["confirmed_deficit"] / 60, 1),
            "floor_heating_minutes": round(row["floor"] / 60, 1),
            "forecast_mae_c": round(row["forecast_error"] / n, 3) if n else None,
            "forecast_samples": n, "failed_commands": row["failures"],
        }

    def report(self):
        rows = {k: self.summary(v) for k, v in self.days.items()}
        completed = [row for key, row in self.days.items() if key != self.today]
        advice = []
        for field, message in (
            ("under", "Частый недогрев. Проверьте нагрев батареи и дневной предел обдува."),
            ("over", "Частый перегрев. Проверьте раннюю остановку радиатора и снижение цели перед сном."),
        ):
            if sum(r["seconds"] >= 3600 and r[field] >= r["seconds"] * 0.2 for r in completed) >= 2:
                advice.append(message)
        if sum(r["failures"] >= 3 for r in completed) >= 2:
            advice.append("Повторяются ошибки команд. Проверьте связь с приборами до изменения настроек.")
        if sum(r["forecasts"] >= 10 and r["forecast_error"] / r["forecasts"] > 0.5 for r in completed) >= 2:
            advice.append("Ошибка прогноза превышает 0,5 °C. Проверьте калибровку и горизонт прогноза.")
        return {"date": self.today, "days": rows, "recommendations": advice}
