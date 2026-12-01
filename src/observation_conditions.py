"""Observation-status evaluation for measured weather conditions."""

from datetime import datetime, timedelta
import math


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _valid(row, fields):
    for field in fields:
        value = _number(row.get(field))
        if value is None or (field == "rain_hour" and value < 0):
            return False
    return True


def danger_conditions(row):
    """Return rain and dew danger flags for one recorded measurement."""
    rain = _number(row.get("rain_hour"))
    temperature = _number(row.get("temperature"))
    dew_point = _number(row.get("dew_point"))
    return (
        rain is not None and rain > 7.6,
        temperature is not None and dew_point is not None and temperature == dew_point,
    )


def danger_days(records):
    """Return calendar dates with at least one recorded danger condition."""
    days = set()
    for row in records:
        timestamp = row.get("date")
        if isinstance(timestamp, datetime) and timestamp.date() not in days:
            if any(danger_conditions(row)):
                days.add(timestamp.date())
    return days


def _covered(rows, fields, now, duration, max_gap):
    start = now - duration
    selected = [
        row for row in rows
        if start <= row["date"] <= now and _valid(row, fields)
    ]
    if not selected:
        return False
    times = [start] + [row["date"] for row in selected] + [now]
    return all(b - a <= max_gap for a, b in zip(times, times[1:]))


def merge_observation_records(history, live):
    """Use live acquisitions in their covered period and history before it."""
    live = [row for row in live if isinstance(row.get("date"), datetime)]
    if not live:
        return list(history)
    live_start = min(row["date"] for row in live)
    return [
        row for row in history
        if isinstance(row.get("date"), datetime) and row["date"] < live_start
    ] + live


def _phase_angle(instant):
    """Approximate lunar phase using the dashboard's solar/lunar model, in UTC."""
    delta = (instant - datetime(2000, 1, 1, 12)).total_seconds() / 86400
    solar_anomaly = math.radians((357.528 + 0.9856003 * delta) % 360)
    lunar_anomaly = math.radians((134.963 + 13.064993 * delta) % 360)
    sun = 280.466 + 0.9856474 * delta + 1.915 * math.sin(solar_anomaly) + 0.020 * math.sin(2 * solar_anomaly)
    moon = 218.316 + 13.176396 * delta + 6.289 * math.sin(lunar_anomaly)
    return (moon - sun) % 360


def in_new_moon_window(night_date, utc_offset_hours=-3, total_window_nights=15):
    """Return whether the night is within the centered local new-moon window."""
    offset = timedelta(hours=utc_offset_hours)
    half_window = max(0, int(total_window_nights) // 2)
    first = datetime.combine(night_date - timedelta(days=half_window), datetime.min.time())
    for day in range(2 * half_window + 1):
        start = first + timedelta(days=day)
        end = start + timedelta(days=1)
        if _phase_angle(start - offset) > 300 and _phase_angle(end - offset) < 60:
            return True
    return False


def evaluate_observation_conditions(records, now, in_window, max_gap_seconds):
    """Return status, with danger taking precedence even outside the window.

    The three-hour rain rule sums recorded hourly readings, not precipitation.
    """
    rows = sorted(
        (row for row in records if isinstance(row.get("date"), datetime)
         and now - timedelta(hours=3) <= row["date"] <= now),
        key=lambda row: row["date"],
    )
    recent_30 = [row for row in rows if row["date"] >= now - timedelta(minutes=30)]
    recent_60 = [row for row in rows if row["date"] >= now - timedelta(hours=1)]

    danger_rain_or_dew = any(
        rain or dew for rain, dew in map(danger_conditions, recent_60)
    )
    if danger_rain_or_dew:
        return "Perigo"
    if in_window is False:
        return "Fora da janela"
    if in_window is None:
        return "Sem dados"

    red_wind = sum(
        1 for row in recent_30
        if _number(row.get("wind_speed")) is not None and _number(row["wind_speed"]) >= 12
    ) >= 3
    red_dew = any(
        _valid(r, ("temperature", "dew_point"))
        and _number(r["temperature"]) <= _number(r["dew_point"]) + 3
        for r in recent_30
    )
    red_rain = any(_valid(r, ("rain_hour",)) and _number(r["rain_hour"]) > 0 for r in rows)
    if red_wind or red_dew or red_rain:
        return "Ruins"

    gap = timedelta(seconds=max_gap_seconds)
    if (
        not _covered(rows, ("wind_speed",), now, timedelta(minutes=30), gap)
        or not _covered(rows, ("temperature", "dew_point"), now, timedelta(minutes=30), gap)
        or not _covered(rows, ("rain_hour",), now, timedelta(hours=3), gap)
    ):
        return "Sem dados"
    return "Boas"
