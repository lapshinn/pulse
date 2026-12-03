"""API tests for POST /imports/activate and dataset persistence."""

import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.state import InMemoryState

client = TestClient(app)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"

SLEEP_CSV = (
    "timestamp;stage;duration_sec\n"
    "2026-09-01T21:30:00Z;deep;3600\n"
    "2026-09-01T22:30:00Z;light;7200\n"
    "2026-09-01T23:50:00Z;awake;600\n"
    "2026-09-02T21:10:00Z;rem;5400\n"
)
HRV_CSV = "date,rmssd_ms\n2026-09-02,52\n"
FITNESS_CSV = (
    "timestamp,type,value\n"
    "2026-09-01T10:00:00Z,heart_rate,60\n"
    "2026-09-01T10:30:00Z,heart_rate,62\n"
    "2026-09-01T10:00:00Z,spo2,97\n"
    "2026-09-01T12:00:00Z,steps,7000\n"
)
PROFILE_JSON = '{"timezone": "UTC"}'


def _multipart():
    return [
        ("files", ("hlth_center_sleep_data.csv", SLEEP_CSV, "text/csv")),
        ("files", ("hlth_center_hrv_data.csv", HRV_CSV, "text/csv")),
        ("files", ("hlth_center_fitness_data.csv", FITNESS_CSV, "text/csv")),
    ]


def test_inspect_reports_parser_available():
    response = client.post("/api/v1/imports/inspect", files=_multipart()[:1])
    assert response.status_code == 200
    assert response.json()["parser_available"] is True


def test_activate_import_switches_dashboard_to_real_data():
    response = client.post(
        "/api/v1/imports/activate",
        files=_multipart(),
        data={"profile": PROFILE_JSON},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "import"
    assert payload["days"] == 2
    assert payload["start_date"] == "2026-09-01"
    assert payload["end_date"] == "2026-09-02"

    health = client.get("/api/v1/health").json()
    assert health["data_active"] is True
    assert health["active_scenario"] == "import"

    dashboard = client.get(
        "/api/v1/dashboard", params={"period": 7, "date": "2026-09-02"}
    )
    assert dashboard.status_code == 200
    quality = dashboard.json()["quality"]
    assert quality["source"] == "import"
    assert quality["scenario"] == "import"


def test_activate_without_recognized_rows_is_rejected():
    response = client.post(
        "/api/v1/imports/activate",
        files=[("files", ("custom_export.csv", "a;b\n", "text/csv"))],
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "no_recognized_data"


def test_activate_with_invalid_profile_json_is_rejected():
    response = client.post(
        "/api/v1/imports/activate",
        files=_multipart()[:1],
        data={"profile": '{"timezone": "Mars/Olympus"}'},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_profile"


def test_imported_dataset_survives_state_reload():
    client.post(
        "/api/v1/imports/activate",
        files=_multipart(),
        data={"profile": PROFILE_JSON},
    )

    backup_dir = DATA_DIR.parent / "data_backup_test"
    if DATA_DIR.exists():
        shutil.copytree(DATA_DIR, backup_dir, dirs_exist_ok=True)
    try:
        reloaded = InMemoryState()
        restored = reloaded.snapshot().dataset
        assert restored is not None
        assert str(restored.scenario) == "import"
        assert len(restored.records) == 2
    finally:
        if backup_dir.exists():
            shutil.rmtree(DATA_DIR, ignore_errors=True)
            shutil.move(str(backup_dir), str(DATA_DIR))
