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

    assert read_settings() == {
        "theme": "system", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://monochrome.tf/search/{query}",
    }
    saved = write_settings({"theme": "dark", "advanced_mode": True, "max_workers": 3})
    assert saved == {
        "theme": "dark", "advanced_mode": True, "max_workers": 3,
        "replacement_search_url": "https://monochrome.tf/search/{query}",
    }
    assert json.loads(settings_file.read_text()) == saved
    assert settings_file.stat().st_mode & 0o777 == 0o600


def test_settings_api_validates_and_persists(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    assert client.get("/api/settings").json() == {
        "theme": "system", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://monochrome.tf/search/{query}",
    }
    response = client.put(
        "/api/settings",
        json={"theme": "light", "advanced_mode": True, "max_workers": 2,
              "replacement_search_url": "https://example.test/search/{artist}/{album}/{track}?q={query}"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "theme": "light", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://example.test/search/{artist}/{album}/{track}?q={query}",
    }
    assert client.get("/api/settings").json() == response.json()


def test_settings_api_rejects_unknown_theme(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    response = settings_client().put(
        "/api/settings",
        json={"theme": "neon", "advanced_mode": False, "max_workers": 1},
    )
    assert response.status_code == 422


def test_settings_api_allows_disabling_replacement_search(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    response = client.put("/api/settings", json={
        "theme": "system", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "",
    })
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""
    assert client.get("/api/settings").json()["replacement_search_url"] == ""


def test_settings_api_rejects_unsafe_replacement_search_urls(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    for template in (
        "http://example.test/search/{query}",
        "javascript:alert(1)",
        "https://example.test/search/{unknown}",
        "https://user:pass@example.test/search/{query}",
        "https://example.test:bad/search/{query}",
        "https://example.test:99999/search/{query}",
    ):
        response = client.put("/api/settings", json={
            "theme": "system", "advanced_mode": False, "max_workers": 1,
            "replacement_search_url": template,
        })
        assert response.status_code == 422



def test_legacy_settings_file_gets_monochrome_default(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
    }))
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import read_settings

    assert read_settings()["replacement_search_url"] == "https://monochrome.tf/search/{query}"


def test_older_settings_client_preserves_custom_replacement_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    custom_url = "https://clone.example/search/{artist}/{album}/{track}"
    first = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": custom_url,
    })
    assert first.status_code == 200
    # Simulate a still-open browser tab from before this setting existed.
    legacy = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    })
    assert legacy.status_code == 200
    assert legacy.json()["replacement_search_url"] == custom_url

    # Simulate a rollback to an older version that rewrites only the legacy
    # settings.json keys. The sidecar must retain the user's chosen provider.
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    }))
    assert client.get("/api/settings").json()["replacement_search_url"] == custom_url

def test_production_app_registers_settings_api(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    from app.main import app

    client = TestClient(app)
    response = client.get("/api/settings")
    assert response.status_code == 200
    assert response.json() == {
        "theme": "system", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://monochrome.tf/search/{query}",
    }


def test_settings_api_rejects_worker_count_outside_safe_bounds(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    for workers in (1, 4):
        response = client.put(
            "/api/settings",
            json={"theme": "system", "advanced_mode": False, "max_workers": workers},
        )
        assert response.status_code == 200
        assert response.json()["max_workers"] == workers

    for workers in (0, 5, -1, 1.5):
        response = client.put(
            "/api/settings",
            json={"theme": "system", "advanced_mode": False, "max_workers": workers},
        )
        assert response.status_code == 422



def test_settings_rejects_malformed_hostnames(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    for template in (
        "https://exa mple.test/search/{query}",
        "https://example..test/search/{query}",
        "https://-example.test/search/{query}",
        "https://example_.test/search/{query}",
    ):
        response = client.put("/api/settings", json={
            "theme": "system", "advanced_mode": False, "max_workers": 1,
            "replacement_search_url": template,
        })
        assert response.status_code == 422


def test_settings_sidecar_cannot_collide_with_primary_file(monkeypatch, tmp_path):
    settings_file = tmp_path / "replacement-search.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import read_settings, replacement_search_settings_path, write_settings

    write_settings({
        "theme": "dark", "advanced_mode": True, "max_workers": 3,
        "replacement_search_url": "https://clone.example/search/{query}",
    })
    sidecar = replacement_search_settings_path()
    assert sidecar != settings_file
    assert sidecar.name == "replacement-search.replacement-search.json"
    assert json.loads(settings_file.read_text())["theme"] == "dark"
    assert read_settings()["replacement_search_url"] == "https://clone.example/search/{query}"


def test_settings_write_failure_restores_both_files(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app import settings as settings_module

    client = settings_client()
    original = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    assert original.status_code == 200
    sidecar = settings_module.replacement_search_settings_path()
    primary_before = settings_file.read_bytes()
    sidecar_before = sidecar.read_bytes()

    real_write = settings_module._write_json_atomic

    def fail_primary(path, payload):
        if path == settings_file:
            raise OSError("simulated primary settings write failure")
        return real_write(path, payload)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary)
    failed = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert failed.status_code == 500
    assert settings_file.read_bytes() == primary_before
    assert sidecar.read_bytes() == sidecar_before
    assert client.get("/api/settings").json()["replacement_search_url"] == "https://old.example/search/{query}"



def test_damaged_search_sidecar_does_not_block_unrelated_settings(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import read_settings, replacement_search_settings_path

    fallback_url = "https://fallback.example/search/{query}"
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": fallback_url,
    }))
    sidecar = replacement_search_settings_path()
    sidecar.write_text("{ invalid json")
    client = settings_client()

    assert client.get("/api/settings").json()["replacement_search_url"] == fallback_url
    damaged_bytes = sidecar.read_bytes()
    response = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    })
    assert response.status_code == 200
    assert response.json()["theme"] == "light"
    assert sidecar.read_bytes() == damaged_bytes
    assert read_settings()["replacement_search_url"] == fallback_url

    repaired = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://repaired.example/search/{query}",
    })
    assert repaired.status_code == 200
    assert client.get("/api/settings").json()["replacement_search_url"] == "https://repaired.example/search/{query}"
