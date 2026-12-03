"""Parser for Mi Fitness ZIP/CSV exports.

Turns the CSV categories recognized by ``import_inspector`` into a daily
``ImportedDataset`` for the dashboard. Column names vary between Mi Fitness
versions and regions, so every metric is resolved through alias lists and
missing signals stay ``None`` instead of being guessed.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import PurePosixPath
from typing import Mapping
from zoneinfo import ZoneInfo

from app.services.demo_data import DailyRecord, HeartRateSample
from app.services.import_inspector import RECOGNIZED_FILES, FilePayload

IMPORT_SCENARIO = "import"

_STAGE_ALIASES = {
    "deep": "deep",
    "deep_sleep": "deep",
    "глубокий": "deep",
    "глубокий сон": "deep",
    "rem": "rem",
    "rem_sleep": "rem",
    "быстрый": "rem",
    "быстрый сон": "rem",
    "light": "light",
    "light_sleep": "light",
    "лёгкий": "light",
    "легкий": "light",
    "лёгкий сон": "light",
    "awake": "awake",
    "бодрствование": "awake",
}

_STAGES = ("deep", "rem", "light", "awake")

_METRIC_PATTERNS = (
    ("heart_rate", ("heart", "hr", "bpm", "пульс")),
    ("spo2", ("spo2", "oxygen", "o2", "насыщение")),
    ("stress", ("stress", "стресс")),
    ("steps", ("step", "шаг")),
    ("calories", ("calor", "калор")),
)

_HR_KEYS = ("bpm", "heart_rate", "heart_rate_value", "hr", "pulse")
_SPO2_KEYS = ("spo2", "spo2_value", "spo2_avg", "oxygen_saturation", "oxygen")
_STRESS_KEYS = ("stress", "stress_score", "stress_value")
_STEPS_KEYS = ("steps", "step_count", "steps_count", "step")
_CALORIES_KEYS = ("calories", "calories_kcal", "calories_burned", "calorie")
_TYPE_KEYS = ("type", "metric", "name", "data_type", "signal", "measurement")
_VALUE_KEYS = ("value", "val", "amount", "reading", "count", "score")
_TIMESTAMP_KEYS = ("timestamp", "time", "datetime", "start_time", "start_ts", "date_time")

_AGGREGATED_ALIASES: Mapping[str, tuple[str, ...]] = {
    "resting_hr": ("resting_hr", "resting_heart_rate", "rhr", "resting_hr_bpm"),
    "steps": _STEPS_KEYS,
    "calories_kcal": _CALORIES_KEYS,
    "spo2_average": ("spo2_average", "spo2_avg", "avg_spo2", "spo2", "oxygen_saturation"),
    "stress_average": ("stress_average", "stress_avg", "avg_stress", "stress"),
    "sleep_minutes": (
        "sleep_minutes",
        "total_sleep_minutes",
        "sleep_duration_minutes",
        "sleep_duration",
        "total_sleep",
    ),
    "time_in_bed_minutes": ("time_in_bed_minutes", "in_bed_minutes", "time_in_bed"),
    "stage_minutes.deep": ("deep_minutes", "deep_sleep_minutes", "deep_sleep", "deep"),
    "stage_minutes.rem": ("rem_minutes", "rem_sleep_minutes", "rem_sleep", "rem"),
    "stage_minutes.light": ("light_minutes", "light_sleep_minutes", "light_sleep", "light"),
    "stage_minutes.awake": ("awake_minutes", "awake_sleep_minutes", "awake_sleep", "awake"),
    "vo2max": ("vo2max", "vo2_max"),
    "hrv_rmssd": ("rmssd_ms", "rmssd", "hrv_rmssd", "hrv"),
    "bedtime_minute": ("bedtime_minute", "bedtime"),
}

_DATE_KEYS = ("date", "day", "local_date", "date_local", "timestamp")


@dataclass(frozen=True)
class ImportedDataset:
    """Dataset built from a real Mi Fitness export (same shape as DemoDataset)."""

    scenario: str = IMPORT_SCENARIO
    seed: int = 0
    records: tuple[DailyRecord, ...] = ()
    heart_rate_samples: tuple[HeartRateSample, ...] = ()

    @property
    def start_date(self) -> date:
        return self.records[0].date

    @property
    def end_date(self) -> date:
        return self.records[-1].date


@dataclass(frozen=True)
class ImportParseResult:
    dataset: ImportedDataset
    skipped_rows: int
    warnings: tuple[str, ...]


def _decode_text(content: bytes) -> str | None:
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _read_rows(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    delimiter = ","
    if lines:
        try:
            delimiter = csv.Sniffer().sniff(lines[0], delimiters=",;\t").delimiter
        except csv.Error:
            pass
    rows: list[dict[str, str]] = []
    for raw in csv.DictReader(io.StringIO(text), delimiter=delimiter):
        row: dict[str, str] = {}
        for key, value in raw.items():
            if key is None:
                continue
            row[key.strip().casefold()] = (value or "").strip()
        rows.append(row)
    return rows


def _find_key(row: Mapping[str, str], aliases: tuple[str, ...]) -> str | None:
    for alias in aliases:
        if alias in row:
            return alias
    return None


def _field(row: Mapping[str, str], aliases: tuple[str, ...]) -> str | None:
    key = _find_key(row, aliases)
    if key is None or row[key] == "":
        return None
    return row[key]


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    normalized = value.replace(",", ".")
    try:
        return float(normalized)
    except ValueError:
        return None


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = value.strip()
    if re.fullmatch(r"\d{10,14}", cleaned):
        number = int(cleaned)
        if number > 10**12:
            number //= 1000  # milliseconds
        return datetime.fromtimestamp(number, tz=timezone.utc)
    iso = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _local_date(moment: datetime, tz: ZoneInfo) -> date:
    return moment.astimezone(tz).date()


def _metric_type(raw: str) -> str | None:
    normalized = raw.strip().casefold()
    for metric, patterns in _METRIC_PATTERNS:
        if any(pattern in normalized for pattern in patterns):
            return metric
    return None


def _parse_sleep(
    rows: list[dict[str, str]],
    tz: ZoneInfo,
) -> tuple[dict[date, dict[str, float]], int]:
    nights: dict[date, dict[str, float]] = defaultdict(
        lambda: {
            "sleep_minutes": 0.0,
            "time_in_bed_minutes": 0.0,
            "deep": 0.0,
            "rem": 0.0,
            "light": 0.0,
            "awake": 0.0,
            "first_start": None,
        }
    )
    skipped = 0
    for row in rows:
        timestamp = _parse_timestamp(_field(row, _TIMESTAMP_KEYS))
        stage_raw = _field(row, ("stage", "sleep_stage", "state"))
        duration = _parse_float(
            _field(row, ("duration_sec", "duration_seconds", "duration"))
        )
        stage = _STAGE_ALIASES.get((stage_raw or "").strip().casefold())
        if timestamp is None or stage is None or duration is None:
            skipped += 1
            continue
        minutes = max(duration, 0.0) / 60.0
        wake_date = _local_date(timestamp + timedelta(seconds=max(duration, 0.0)), tz)
        night = nights[wake_date]
        night[stage] += minutes
        night["time_in_bed_minutes"] += minutes
        if stage != "awake":
            night["sleep_minutes"] += minutes
        if night["first_start"] is None or timestamp < night["first_start"]:
            night["first_start"] = timestamp
    for night in nights.values():
        # Bedtime is an offset from the wake-date local midnight: a 23:30
        # bedtime for the night ending on Sep 2 becomes -30 minutes, so the
        # dashboard reconstructs the previous evening correctly.
        first_start: datetime | None = night.pop("first_start")
        if first_start is None:
            night["bedtime_minute"] = None
        else:
            local_start = first_start.astimezone(tz)
            wake_midnight = datetime.combine(
                local_start.date() + timedelta(days=1), time.min
            ).replace(tzinfo=tz)
            night["bedtime_minute"] = round(
                (local_start - wake_midnight).total_seconds() / 60.0, 1
            )
    return dict(nights), skipped


def _parse_hrv(rows: list[dict[str, str]]) -> tuple[dict[date, float], int]:
    values: dict[date, float] = {}
    skipped = 0
    for row in rows:
        day = _parse_date(_field(row, _DATE_KEYS))
        rmssd = _parse_float(_field(row, ("rmssd_ms", "rmssd", "hrv_rmssd", "hrv", "value")))
        if day is None or rmssd is None:
            skipped += 1
            continue
        values[day] = rmssd
    return values, skipped


def _parse_fitness_raw(
    rows: list[dict[str, str]],
    tz: ZoneInfo,
) -> tuple[dict[date, dict[str, float]], list[HeartRateSample], int, set[str]]:
    daily: dict[date, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    samples: dict[datetime, int] = {}
    skipped = 0
    unknown_types: set[str] = set()

    for row in rows:
        timestamp = _parse_timestamp(_field(row, _TIMESTAMP_KEYS))
        type_key = _find_key(row, _TYPE_KEYS)
        values: dict[str, float] = {}
        if type_key is not None:
            metric = _metric_type(row[type_key])
            value = _parse_float(_field(row, _VALUE_KEYS))
            if metric is None:
                if row[type_key]:
                    unknown_types.add(row[type_key])
                skipped += 1
                continue
            if metric == "heart_rate" and timestamp is None:
                skipped += 1
                continue
            if value is not None:
                values[metric] = value
        else:
            if timestamp is None:
                skipped += 1
                continue
            for metric, keys in (
                ("heart_rate", _HR_KEYS),
                ("spo2", _SPO2_KEYS),
                ("stress", _STRESS_KEYS),
                ("steps", _STEPS_KEYS),
                ("calories", _CALORIES_KEYS),
            ):
                parsed = _parse_float(_field(row, keys))
                if parsed is not None:
                    values[metric] = parsed

        if timestamp is None:
            skipped += 1
            continue
        day = _local_date(timestamp, tz)

        bpm = values.get("heart_rate")
        if bpm is not None:
            samples.setdefault(timestamp, int(round(bpm)))
        for metric, bucket in (("spo2", "spo2"), ("stress", "stress")):
            value = values.get(metric)
            if value is not None:
                daily[day][bucket].append(value)
        # Raw logs are assumed cumulative for steps and calories: the daily
        # value is the last (maximum) reading of the day.
        for metric, bucket in (("steps", "steps"), ("calories", "calories")):
            value = values.get(metric)
            if value is not None:
                daily[day][bucket].append(value)

    aggregated: dict[date, dict[str, float]] = {}
    for day, buckets in daily.items():
        entry: dict[str, float] = {}
        if buckets.get("spo2"):
            entry["spo2_average"] = sum(buckets["spo2"]) / len(buckets["spo2"])
        if buckets.get("stress"):
            entry["stress_average"] = sum(buckets["stress"]) / len(buckets["stress"])
        if buckets.get("steps"):
            entry["steps"] = max(buckets["steps"])
        if buckets.get("calories"):
            entry["calories_kcal"] = max(buckets["calories"])
        aggregated[day] = entry

    ordered_samples = tuple(
        HeartRateSample(timestamp_utc=moment, bpm=bpm)
        for moment, bpm in sorted(samples.items())
    )
    return aggregated, ordered_samples, skipped, unknown_types


def _parse_aggregated(rows: list[dict[str, str]]) -> tuple[dict[date, dict[str, float]], int]:
    per_day: dict[date, dict[str, float]] = {}
    skipped = 0
    for row in rows:
        day = _parse_date(_field(row, _DATE_KEYS))
        if day is None:
            timestamp = _parse_timestamp(_field(row, _TIMESTAMP_KEYS))
            day = _local_date(timestamp, ZoneInfo("UTC")) if timestamp else None
        if day is None:
            skipped += 1
            continue
        entry: dict[str, float] = {}
        for field_name, aliases in _AGGREGATED_ALIASES.items():
            raw = _field(row, aliases)
            if raw is None:
                continue
            if field_name == "bedtime_minute":
                parsed = _parse_bedtime(raw)
            else:
                parsed = _parse_float(raw)
            if parsed is not None:
                entry[field_name] = parsed
        if entry:
            per_day[day] = entry
    return per_day, skipped


def _parse_bedtime(raw: str) -> float | None:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw.strip())
    if match:
        return int(match.group(1)) * 60 + int(match.group(2))
    return _parse_float(raw)


def parse_mi_fitness(
    payloads: list[FilePayload],
    timezone_name: str,
) -> ImportParseResult:
    tz = ZoneInfo(timezone_name)
    warnings: list[str] = []
    skipped_total = 0
    per_day: dict[date, dict[str, float]] = {}
    stage_minutes: dict[date, dict[str, float]] = {}
    hrv: dict[date, float] = {}
    hr_samples: list[HeartRateSample] = []

    for payload in payloads:
        basename = PurePosixPath(payload.name.replace("\\", "/")).name.casefold()
        category = RECOGNIZED_FILES.get(basename)
        if category is None:
            continue
        text = _decode_text(payload.content)
        if text is None:
            warnings.append(f"{payload.name}: could not decode as UTF-8/CP1251, skipped")
            continue
        rows = _read_rows(text)
        if category == "sleep":
            nights, skipped = _parse_sleep(rows, tz)
            skipped_total += skipped
            for day, night in nights.items():
                stage_minutes[day] = {
                    stage: round(night[stage], 1) for stage in _STAGES
                }
                fields = per_day.setdefault(day, {})
                fields["sleep_minutes"] = round(night["sleep_minutes"], 1)
                fields["time_in_bed_minutes"] = round(
                    night["time_in_bed_minutes"], 1
                )
                fields["bedtime_minute"] = night["bedtime_minute"]
        elif category == "hrv":
            values, skipped = _parse_hrv(rows)
            skipped_total += skipped
            for day, value in values.items():
                per_day.setdefault(day, {}).setdefault("hrv_rmssd", value)
        elif category == "fitness_raw":
            daily, samples, skipped, unknown_types = _parse_fitness_raw(rows, tz)
            skipped_total += skipped
            hr_samples.extend(samples)
            for day, entry in daily.items():
                target = per_day.setdefault(day, {})
                for key, value in entry.items():
                    target.setdefault(key, value)
            if unknown_types:
                warnings.append(
                    "fitness_raw: ignored unknown metric types: "
                    + ", ".join(sorted(unknown_types))
                )
            if daily:
                warnings.append(
                    "fitness_raw: steps/calories taken as the daily maximum "
                    "(cumulative log assumed)"
                )
        elif category == "aggregated_fitness":
            values, skipped = _parse_aggregated(rows)
            skipped_total += skipped
            for day, entry in values.items():
                target = per_day.setdefault(day, {})
                stages = entry.pop("stage_minutes.deep", None)
                if stages is not None:
                    stage_minutes.setdefault(day, {}).setdefault("deep", stages)
                stages = entry.pop("stage_minutes.rem", None)
                if stages is not None:
                    stage_minutes.setdefault(day, {}).setdefault("rem", stages)
                stages = entry.pop("stage_minutes.light", None)
                if stages is not None:
                    stage_minutes.setdefault(day, {}).setdefault("light", stages)
                stages = entry.pop("stage_minutes.awake", None)
                if stages is not None:
                    stage_minutes.setdefault(day, {}).setdefault("awake", stages)
                for key, value in entry.items():
                    target.setdefault(key, value)
        # workouts category: recognized but intentionally not converted yet;
        # the dashboard shows zones as unavailable instead of guessing.

    days = sorted(per_day)
    if not days:
        return ImportParseResult(
            dataset=ImportedDataset(),
            skipped_rows=skipped_total,
            warnings=tuple(warnings),
        )

    records: list[DailyRecord] = []
    for day in days:
        fields = per_day[day]
        stages = stage_minutes.get(day)
        steps = fields.get("steps")
        records.append(
            DailyRecord(
                date=day,
                resting_hr=fields.get("resting_hr"),
                hrv_rmssd=fields.get("hrv_rmssd"),
                spo2_average=fields.get("spo2_average"),
                stress_average=fields.get("stress_average"),
                sleep_minutes=fields.get("sleep_minutes"),
                time_in_bed_minutes=fields.get("time_in_bed_minutes"),
                stage_minutes=stages,
                bedtime_minute=fields.get("bedtime_minute"),
                zone_minutes=None,
                vo2max=fields.get("vo2max"),
                steps=int(round(steps)) if steps is not None else None,
                calories_kcal=fields.get("calories_kcal"),
            )
        )

    return ImportParseResult(
        dataset=ImportedDataset(
            records=tuple(records),
            heart_rate_samples=tuple(hr_samples),
        ),
        skipped_rows=skipped_total,
        warnings=tuple(warnings),
    )
