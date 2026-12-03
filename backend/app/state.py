from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from threading import RLock
from typing import Any

from pydantic import ValidationError

from app.schemas.models import DemoScenario, Profile
from app.services.demo_data import (
    DailyRecord,
    DemoDataset,
    HeartRateSample,
    generate_demo_dataset,
)
from app.services.mi_fitness_parser import IMPORT_SCENARIO, ImportedDataset

logger = logging.getLogger("health_dashboard.state")


@dataclass(frozen=True)
class AppSnapshot:
    profile: Profile
    dataset: DemoDataset | ImportedDataset | None


def _dataset_to_payload(dataset: DemoDataset | ImportedDataset) -> dict[str, Any]:
    source = IMPORT_SCENARIO if isinstance(dataset, ImportedDataset) else "demo"
    return {
        "source": source,
        "scenario": str(dataset.scenario),
        "seed": dataset.seed,
        "records": [
            {
                "date": record.date.isoformat(),
                "resting_hr": record.resting_hr,
                "hrv_rmssd": record.hrv_rmssd,
                "spo2_average": record.spo2_average,
                "stress_average": record.stress_average,
                "sleep_minutes": record.sleep_minutes,
                "time_in_bed_minutes": record.time_in_bed_minutes,
                "stage_minutes": (
                    dict(record.stage_minutes) if record.stage_minutes else None
                ),
                "bedtime_minute": record.bedtime_minute,
                "zone_minutes": list(record.zone_minutes) if record.zone_minutes else None,
                "vo2max": record.vo2max,
                "steps": record.steps,
                "calories_kcal": record.calories_kcal,
            }
            for record in dataset.records
        ],
        "heart_rate_samples": [
            {"timestamp_utc": sample.timestamp_utc.isoformat(), "bpm": sample.bpm}
            for sample in dataset.heart_rate_samples
        ],
    }


def _dataset_from_payload(payload: dict[str, Any]) -> DemoDataset | ImportedDataset:
    records = tuple(
        DailyRecord(
            date=date.fromisoformat(item["date"]),
            resting_hr=item["resting_hr"],
            hrv_rmssd=item["hrv_rmssd"],
            spo2_average=item["spo2_average"],
            stress_average=item["stress_average"],
            sleep_minutes=item["sleep_minutes"],
            time_in_bed_minutes=item["time_in_bed_minutes"],
            stage_minutes=item["stage_minutes"],
            bedtime_minute=item["bedtime_minute"],
            zone_minutes=(
                tuple(item["zone_minutes"]) if item["zone_minutes"] else None
            ),
            vo2max=item["vo2max"],
            steps=item["steps"],
            calories_kcal=item["calories_kcal"],
        )
        for item in payload["records"]
    )
    samples = tuple(
        HeartRateSample(
            timestamp_utc=datetime.fromisoformat(item["timestamp_utc"]),
            bpm=int(item["bpm"]),
        )
        for item in payload["heart_rate_samples"]
    )
    if payload.get("source") == IMPORT_SCENARIO:
        return ImportedDataset(
            scenario=IMPORT_SCENARIO,
            seed=int(payload.get("seed", 0)),
            records=records,
            heart_rate_samples=samples,
        )
    return DemoDataset(
        scenario=DemoScenario(payload["scenario"]),
        seed=int(payload.get("seed", 0)),
        records=records,
        heart_rate_samples=samples,
    )


class InMemoryState:
    """Process-local health data with small, local profile/dataset files."""

    def __init__(self) -> None:
        self._lock = RLock()
        data_dir = Path(__file__).resolve().parents[2] / "data"
        self._profile_path = data_dir / "profile.json"
        self._dataset_path = data_dir / "dataset.json"
        self._profile = self._load_profile()
        self._dataset: DemoDataset | ImportedDataset | None = self._load_dataset()

    def _load_profile(self) -> Profile:
        try:
            return Profile.model_validate_json(self._profile_path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError):
            return Profile()

    def _save_profile(self, profile: Profile) -> None:
        self._profile_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._profile_path.with_suffix(".tmp")
        temporary.write_text(profile.model_dump_json(indent=2), encoding="utf-8")
        temporary.replace(self._profile_path)

    def _load_dataset(self) -> DemoDataset | ImportedDataset | None:
        try:
            payload = _dataset_from_payload(
                json.loads(self._dataset_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValidationError, ValueError, KeyError, TypeError):
            return None
        if not payload.records:
            return None
        return payload

    def _save_dataset(self, dataset: DemoDataset | ImportedDataset) -> None:
        self._dataset_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._dataset_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(_dataset_to_payload(dataset), indent=2),
            encoding="utf-8",
        )
        temporary.replace(self._dataset_path)

    def snapshot(self) -> AppSnapshot:
        with self._lock:
            return AppSnapshot(
                profile=self._profile.model_copy(deep=True),
                dataset=self._dataset,
            )

    def profile(self) -> Profile:
        return self.snapshot().profile

    def update_profile(self, profile: Profile) -> Profile:
        with self._lock:
            self._profile = profile.model_copy(deep=True)
            self._save_profile(self._profile)
            return self._profile.model_copy(deep=True)

    def activate_demo(self, scenario: DemoScenario) -> DemoDataset:
        with self._lock:
            dataset = generate_demo_dataset(scenario, self._profile.timezone)
            self._dataset = dataset
            self._save_dataset(dataset)
            return dataset

    def activate_imported(self, dataset: ImportedDataset) -> ImportedDataset:
        with self._lock:
            self._dataset = dataset
            self._save_dataset(dataset)
            return dataset

    def reset(self) -> None:
        """Restore initial in-memory state; intended for app lifecycle and tests."""
        with self._lock:
            self._profile = Profile()
            self._dataset = None


state = InMemoryState()
