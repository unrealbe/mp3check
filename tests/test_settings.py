import json

from fastapi import FastAPI
from fastapi.testclient import TestClient


def settings_client():
    from app.settings import make_router
    app = FastAPI()
    app.include_router(make_router())
    return TestClient(app)


def test_settings_default_and_persist(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import read_settings, write_settings

    assert read_settings() == {"theme": "system", "advanced_mode": False}
    saved = write_settings({"theme": "dark", "advanced_mode": True})
    assert saved == {"theme": "dark", "advanced_mode": True}
    assert json.loads(settings_file.read_text()) == saved
    assert settings_file.stat().st_mode & 0o777 == 0o600


def test_settings_api_validates_and_persists(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    assert client.get("/api/settings").json() == {"theme": "system", "advanced_mode": False}
    response = client.put("/api/settings", json={"theme": "light", "advanced_mode": True})
    assert response.status_code == 200
    assert response.json() == {"theme": "light", "advanced_mode": True}
    assert client.get("/api/settings").json() == response.json()


def test_settings_api_rejects_unknown_theme(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    response = settings_client().put(
        "/api/settings", json={"theme": "neon", "advanced_mode": False}
    )
    assert response.status_code == 422


def test_production_app_registers_settings_api(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    from app.main import app

    client = TestClient(app)
    response = client.get("/api/settings")
    assert response.status_code == 200
    assert response.json() == {"theme": "system", "advanced_mode": False}
