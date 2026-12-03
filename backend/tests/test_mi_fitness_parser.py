"""Unit tests for the Mi Fitness CSV parser."""

from datetime import datetime, timezone

from app.services.mi_fitness_parser import (
    IMPORT_SCENARIO,
    ImportParseResult,
    parse_mi_fitness,
)
from app.services.import_inspector import FilePayload

TZ = "UTC"


def _payload(name: str, text: str) -> FilePayload:
    return FilePayload(name=name, content=text.encode("utf-8"))


def test_sleep_nights_group_by_wake_date_with_stage_minutes():
    payloads = [
        _payload(
            "hlth_center_sleep_data.csv",
            "timestamp;stage;duration_sec\n"
            "2026-09-01T23:30:00Z;deep;3600\n"
            "2026-09-02T00:30:00Z;light;7200\n"
            "2026-09-02T02:40:00Z;awake;600\n"
            "2026-09-02T21:10:00Z;rem;5400\n",
        )
    ]

    result = parse_mi_fitness(payloads, TZ)

    assert isinstance(result, ImportParseResult)
    assert result.dataset.scenario == IMPORT_SCENARIO
    assert [record.date for record in result.dataset.records] == [
        datetime(2026, 9, 2).date()
    ]
    record = result.dataset.records[0]
    assert record.sleep_minutes == 60 + 120 + 90
    assert record.time_in_bed_minutes == 60 + 120 + 10 + 90
    assert record.stage_minutes == {
        "deep": 60.0,
        "rem": 90.0,
        "light": 120.0,
        "awake": 10.0,
    }
    assert record.bedtime_minute == -30.0


def test_hrv_maps_by_date():
    payloads = [
        _payload(
            "hlth_center_hrv_data.csv",
            "date,rmssd_ms\n2026-09-02,52\n2026-09-03,48\n",
        )
    ]

    result = parse_mi_fitness(payloads, TZ)

    assert {str(record.date): record.hrv_rmssd for record in result.dataset.records} == {
        "2026-09-02": 52.0,
        "2026-09-03": 48.0,
    }


def test_fitness_raw_long_format_aggregates_and_deduplicates():
    payloads = [
        _payload(
            "hlth_center_fitness_data.csv",
            "timestamp,type,value\n"
            "2026-09-01T10:00:00Z,heart_rate,60\n"
            "2026-09-01T10:00:00Z,heart_rate,60\n"
            "2026-09-01T10:30:00Z,heart_rate,62\n"
            "2026-09-01T10:00:00Z,spo2,97\n"
            "2026-09-01T11:00:00Z,steps,3000\n"
            "2026-09-01T12:00:00Z,steps,7000\n",
        )
    ]

    result = parse_mi_fitness(payloads, TZ)

    record = result.dataset.records[0]
    assert record.spo2_average == 97.0
    assert record.steps == 7000
    assert len(result.dataset.heart_rate_samples) == 2
    assert result.dataset.heart_rate_samples[0].bpm == 60
    assert result.dataset.heart_rate_samples[0].timestamp_utc == datetime(
        2026, 9, 1, 10, 0, tzinfo=timezone.utc
    )
    assert any("cumulative" in warning for warning in result.warnings)


def test_aggregated_fills_missing_fields_without_overriding_parsed_ones():
    payloads = [
        _payload(
            "hlth_center_sleep_data.csv",
            "timestamp;stage;duration_sec\n2026-09-02T21:00:00Z;deep;3600\n",
        ),
        _payload(
            "hlth_center_aggregated_fitness_data.csv",
            "date,resting_hr,vo2max,sleep_minutes\n2026-09-02,52,41,999\n",
        ),
    ]

    result = parse_mi_fitness(payloads, TZ)

    record = result.dataset.records[0]
    # sleep stays from the sleep file; aggregated only fills the gaps
    assert record.sleep_minutes == 60.0
    assert record.resting_hr == 52.0
    assert record.vo2max == 41.0


def test_unknown_files_and_garbage_rows_are_skipped_with_warnings():
    payloads = [
        _payload("custom_export.csv", "неизвестно;значение\n"),
        _payload(
            "hlth_center_hrv_data.csv",
            "date,rmssd_ms\nnot-a-date,52\n2026-09-02,\n2026-09-02,44\n",
        ),
    ]

    result = parse_mi_fitness(payloads, TZ)

    assert result.dataset.scenario == IMPORT_SCENARIO
    assert [record.hrv_rmssd for record in result.dataset.records] == [44.0]
    assert result.skipped_rows == 2
    assert not any("unknown metric types" in warning for warning in result.warnings)


def test_empty_recognized_input_yields_empty_dataset():
    payloads = [_payload("readme.txt", "nothing")]

    result = parse_mi_fitness(payloads, TZ)

    assert result.dataset.records == ()
    assert result.dataset.heart_rate_samples == ()
