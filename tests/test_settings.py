import json
from pathlib import Path

import pytest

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
        "replacement_search_url": "",
    }
    saved = write_settings({"theme": "dark", "advanced_mode": True, "max_workers": 3})
    assert saved == {
        "theme": "dark", "advanced_mode": True, "max_workers": 3,
        "replacement_search_url": "",
    }
    assert json.loads(settings_file.read_text()) == saved
    assert settings_file.stat().st_mode & 0o777 == 0o600


def test_settings_api_validates_and_persists(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    assert client.get("/api/settings").json() == {
        "theme": "system", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "",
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



def test_legacy_settings_file_defaults_to_disabled_search(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
    }))
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import read_settings

    assert read_settings()["replacement_search_url"] == ""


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
        "replacement_search_url": "",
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
        "https://999.999.999.999/search/{query}",
        "https://1.2.3.999/search/{query}",
        "https://foo.123/search/{query}",
        "https://xn--a/search/{query}",
        "https://[fe80::1%25eth0]/search/{query}",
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


def test_replacement_search_sidecar_never_overwrites_library_database(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    database_file = tmp_path / "settings.replacement-search.json"
    original_database = b"SQLite database bytes must remain untouched"
    database_file.write_bytes(original_database)
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    monkeypatch.setenv("MP3CHECK_DB", str(database_file))

    response = settings_client().put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://clone.example/search/{query}",
    })
    assert response.status_code == 500
    assert database_file.read_bytes() == original_database
    assert not settings_file.exists()


def test_existing_explicit_policy_is_migrated_to_marker_on_read(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import replacement_search_policy_marker_path, replacement_search_settings_path

    # Simulate an installation upgraded from the pre-marker implementation.
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "",
    }))
    client = settings_client()
    assert not replacement_search_policy_marker_path().exists()

    response = client.get("/api/settings")
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""
    assert replacement_search_policy_marker_path().exists()

    # A subsequent legacy rollback can strip the primary key; the migrated
    # marker still protects the user's explicit opt-out if the sidecar is lost.
    settings_file.write_text(json.dumps({
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    }))
    replacement_search_settings_path().unlink(missing_ok=True)
    assert client.get("/api/settings").json()["replacement_search_url"] == ""


def test_lost_sidecar_after_rollback_fails_closed_when_policy_marker_exists(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()

    saved = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "",
    })
    assert saved.status_code == 200
    from app.settings import replacement_search_policy_marker_path, replacement_search_settings_path

    marker = replacement_search_policy_marker_path()
    sidecar = replacement_search_settings_path()
    assert marker.exists()
    assert sidecar.exists()

    # Simulate an older rollback version rewriting only legacy settings keys,
    # followed by loss of the policy sidecar. The durable marker distinguishes
    # this from a first-time legacy installation and prevents default re-enable.
    settings_file.write_text(json.dumps({
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    }))
    sidecar.unlink()

    response = client.get("/api/settings")
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""


def test_lost_sidecar_uses_valid_primary_policy_when_marker_exists(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    custom_url = "https://clone.example/search/{query}"

    saved = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": custom_url,
    })
    assert saved.status_code == 200
    from app.settings import replacement_search_settings_path

    replacement_search_settings_path().unlink()
    assert client.get("/api/settings").json()["replacement_search_url"] == custom_url


def test_damaged_sidecar_fails_closed_without_a_recoverable_policy(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import replacement_search_policy_marker_path, replacement_search_settings_path

    sidecar = replacement_search_settings_path()
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("{ damaged")
    client = settings_client()
    response = client.get("/api/settings")
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""
    assert replacement_search_policy_marker_path().exists()

    # Even if the damaged sidecar disappears later, the migration marker
    # prevents a fresh legacy default from re-enabling external search.
    sidecar.unlink()
    assert client.get("/api/settings").json()["replacement_search_url"] == ""


def test_explicit_update_repairs_unreadable_sidecar_and_keeps_rollback_backup(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app import settings as settings_module

    client = settings_client()
    original = "https://old.example/search/{query}"
    saved = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": original,
    })
    assert saved.status_code == 200
    sidecar = settings_module.replacement_search_settings_path()
    original_sidecar = sidecar.read_bytes()

    real_read_text = settings_module.Path.read_text
    def unreadable_policy(path, *args, **kwargs):
        if path == sidecar:
            raise PermissionError("simulated unreadable policy sidecar")
        return real_read_text(path, *args, **kwargs)
    monkeypatch.setattr(settings_module.Path, "read_text", unreadable_policy)

    updated = "https://repaired.example/search/{query}"
    response = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": updated,
    })
    assert response.status_code == 200
    assert json.loads(sidecar.read_bytes())["replacement_search_url"] == updated
    assert original_sidecar != sidecar.read_bytes()


def test_corrupt_primary_settings_can_be_rebuilt_with_and_without_sidecar(monkeypatch, tmp_path):
    from app.settings import replacement_search_settings_path

    for index, corrupt in enumerate(("{bad", "[]")):
        settings_file = tmp_path / f"settings-{index}.json"
        monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
        settings_file.write_text(corrupt)
        client = settings_client()
        response = client.put("/api/settings", json={
            "theme": "dark", "advanced_mode": True, "max_workers": 2,
            "replacement_search_url": "",
        })
        assert response.status_code == 200
        assert response.json()["replacement_search_url"] == ""
        assert client.get("/api/settings").json()["replacement_search_url"] == ""

    settings_file = tmp_path / "settings-with-sidecar.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    sidecar = replacement_search_settings_path()
    sidecar.write_text(json.dumps({"replacement_search_url": "https://clone.example/search/{query}"}))
    settings_file.write_text("{bad")
    response = settings_client().put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    })
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == "https://clone.example/search/{query}"
    assert settings_client().get("/api/settings").json()["replacement_search_url"] == "https://clone.example/search/{query}"


def test_corrupt_primary_without_request_or_sidecar_fails_closed(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    settings_file.write_text("[]")
    response = settings_client().put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
    })
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""
    assert settings_client().get("/api/settings").json()["replacement_search_url"] == ""


def test_failed_atomic_sidecar_replacement_preserves_disabled_legacy_policy(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app import settings as settings_module

    # Legacy primary file has no search key; the sidecar is the only record
    # that search was explicitly disabled.
    settings_file.write_text(json.dumps({
        "theme": "system", "advanced_mode": False, "max_workers": 1,
    }))
    sidecar = settings_module.replacement_search_settings_path()
    marker = settings_module.replacement_search_policy_marker_path()
    sidecar.write_text(json.dumps({"replacement_search_url": ""}))
    before = sidecar.read_bytes()
    real_write = settings_module._write_json_atomic

    def fail_before_replace(path, payload):
        if path == sidecar:
            raise KeyboardInterrupt("simulated process interruption before atomic replace")
        return real_write(path, payload)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_before_replace)
    with pytest.raises(KeyboardInterrupt):
        settings_module.write_settings({
            "theme": "dark", "advanced_mode": True, "max_workers": 2,
            "replacement_search_url": "https://clone.example/search/{query}",
        })
    assert sidecar.read_bytes() == before
    assert not marker.exists()
    assert settings_module.read_settings()["replacement_search_url"] == ""


def test_invalid_persisted_search_url_fails_closed(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://foo.123/search/{query}",
    }))
    assert settings_client().get("/api/settings").json()["replacement_search_url"] == ""


def test_concurrent_partial_settings_puts_preserve_both_updates(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import time

    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    from app import settings as settings_module

    client = settings_client()
    real_read = settings_module.read_settings

    def delayed_read():
        result = real_read()
        # Force two unprotected read-modify-write requests to read the same
        # starting state before either can persist its update.
        time.sleep(0.05)
        return result

    monkeypatch.setattr(settings_module, "read_settings", delayed_read)
    start = Barrier(2)

    def save(payload):
        start.wait()
        return client.put("/api/settings", json=payload)

    updates = [{"theme": "dark"}, {"advanced_mode": True}]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(save, updates))
    assert all(response.status_code == 200 for response in responses)
    persisted = client.get("/api/settings").json()
    assert persisted["theme"] == "dark"
    assert persisted["advanced_mode"] is True
    assert persisted["max_workers"] == 1


def test_damaged_sidecar_with_legacy_primary_stays_disabled_on_older_client_put(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import replacement_search_settings_path

    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
    }))
    sidecar = replacement_search_settings_path()
    sidecar.write_text("{ damaged policy")

    client = settings_client()
    assert client.get("/api/settings").json()["replacement_search_url"] == ""

    legacy_update = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
    })
    assert legacy_update.status_code == 200
    assert legacy_update.json()["replacement_search_url"] == ""
    assert sidecar.read_text() == "{ damaged policy"
    assert client.get("/api/settings").json()["replacement_search_url"] == ""



def test_unreadable_primary_settings_can_be_replaced_safely(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    original = json.dumps({
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    settings_file.write_text(original)
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    real_read_text = Path.read_text

    def deny_primary_read(path, *args, **kwargs):
        if path == settings_file:
            raise PermissionError("simulated unreadable primary settings")
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_primary_read)
    response = settings_client().put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://repaired.example/search/{query}",
    })
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == "https://repaired.example/search/{query}"

    saved_settings = json.loads(settings_file.read_bytes())
    assert saved_settings["theme"] == "light"
    assert saved_settings["replacement_search_url"] == "https://repaired.example/search/{query}"



def test_fresh_install_legacy_settings_put_does_not_mark_default_policy_configured(monkeypatch, tmp_path):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    from app.settings import replacement_search_policy_marker_path, replacement_search_settings_path

    client = settings_client()
    assert client.get("/api/settings").json()["replacement_search_url"] == ""

    # An older tab can save unrelated preferences without explicitly saving
    # the default replacement-search policy.
    response = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
    })
    assert response.status_code == 200
    assert response.json()["replacement_search_url"] == ""
    assert "replacement_search_url" not in json.loads(settings_file.read_text())
    assert not replacement_search_policy_marker_path().exists()
    assert not replacement_search_settings_path().exists()
    assert client.get("/api/settings").json()["replacement_search_url"] == ""


def test_settings_backup_falls_back_when_filesystem_does_not_support_hardlinks(monkeypatch, tmp_path):
    import errno
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    initial = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    assert initial.status_code == 200

    def unsupported_hardlink(source, destination):
        raise OSError(errno.EOPNOTSUPP, "hard links are not supported")

    monkeypatch.setattr(settings_module.os, "link", unsupported_hardlink)
    updated = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert updated.status_code == 200
    assert client.get("/api/settings").json()["replacement_search_url"] == "https://new.example/search/{query}"


def test_replacement_search_url_trailing_whitespace_is_normalized(monkeypatch, tmp_path):
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(tmp_path / "settings.json"))
    client = settings_client()
    response = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://provider.example/search/{query}   ",
    })
    assert response.status_code == 200
    expected = "https://provider.example/search/{query}"
    assert response.json()["replacement_search_url"] == expected
    assert client.get("/api/settings").json()["replacement_search_url"] == expected

    from app import settings as settings_module
    settings_module.replacement_search_settings_path().write_text(json.dumps({
        "replacement_search_url": expected + "   ",
    }))
    assert client.get("/api/settings").json()["replacement_search_url"] == expected

    primary = json.loads(settings_module.settings_path().read_text())
    primary["replacement_search_url"] = expected + "   "
    settings_module.settings_path().write_text(json.dumps(primary))
    settings_module.replacement_search_settings_path().unlink()
    assert client.get("/api/settings").json()["replacement_search_url"] == expected


def test_failed_settings_restore_retains_backup_for_recovery(monkeypatch, tmp_path):
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    original = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    assert original.status_code == 200
    original_primary = settings_file.read_bytes()

    real_write = settings_module._write_json_atomic
    real_replace = settings_module.os.replace

    def fail_primary_write(path, payload):
        if path == settings_file:
            raise OSError("simulated primary write failure")
        return real_write(path, payload)

    def fail_primary_restore(source, destination):
        if Path(source).name.startswith(".mp3check-settings-backup-") and destination == settings_file:
            raise OSError("simulated restore failure")
        return real_replace(source, destination)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary_write)
    monkeypatch.setattr(settings_module.os, "replace", fail_primary_restore)
    response = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert response.status_code == 500

    retained = list(tmp_path.glob(".mp3check-settings-backup-*"))
    assert retained, "failed restore must leave a recovery backup on disk"
    assert any(backup.read_bytes() == original_primary for backup in retained)
    detail = response.json()["detail"].lower()
    assert "rollback was incomplete" in detail
    assert "retained" in detail
    assert "manual recovery" in detail


def test_incomplete_first_save_rollback_does_not_claim_missing_backups(monkeypatch, tmp_path):
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    sidecar = settings_module.replacement_search_settings_path()
    real_unlink = Path.unlink

    def fail_sidecar_unlink(path, *args, **kwargs):
        if path == sidecar and path.exists():
            raise OSError("simulated sidecar rollback unlink failure")
        return real_unlink(path, *args, **kwargs)

    real_write = settings_module._write_json_atomic

    def fail_primary_write(path, payload):
        if path == settings_file:
            raise OSError("simulated first primary write failure")
        return real_write(path, payload)

    monkeypatch.setattr(Path, "unlink", fail_sidecar_unlink)
    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary_write)

    failed = settings_client().put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert failed.status_code == 500
    assert sidecar.exists()
    assert settings_module.read_settings()["replacement_search_url"] == "https://new.example/search/{query}"

    detail = failed.json()["detail"].lower()
    assert "new settings may still be active" in detail
    assert "no original backup files were available" in detail
    assert "check the active settings" in detail
    assert not list(tmp_path.glob(".mp3check-*-backup-*"))


def test_settings_backup_chains_hardlink_and_copy_errors(monkeypatch, tmp_path):
    from app import settings as settings_module
    from fastapi import HTTPException

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    settings_file.write_text(json.dumps({
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
    }))

    def fail_link(source, destination):
        raise OSError("hardlink failure")

    def fail_copy(source, destination, *args, **kwargs):
        raise PermissionError("copy failure")

    monkeypatch.setattr(settings_module.os, "link", fail_link)
    monkeypatch.setattr(settings_module.shutil, "copyfileobj", fail_copy)

    with pytest.raises(HTTPException) as raised:
        settings_module.write_settings({
            "theme": "light", "advanced_mode": True, "max_workers": 2,
            "replacement_search_url": "",
        })

    copy_error = raised.value.__context__
    assert isinstance(copy_error, PermissionError)
    assert str(copy_error) == "copy failure"
    assert isinstance(copy_error.__cause__, OSError)
    assert str(copy_error.__cause__) == "hardlink failure"


def test_settings_backup_copy_fallback_keeps_backup_private(monkeypatch, tmp_path):
    import stat
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    settings_module.write_settings({
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    original_copyfileobj = settings_module.shutil.copyfileobj
    observed_modes = []

    def unsupported_hardlink(source, destination):
        raise OSError("hard links are unavailable")

    def verify_private_destination(source, destination, *args, **kwargs):
        mode = stat.S_IMODE(settings_module.os.fstat(destination.fileno()).st_mode)
        observed_modes.append(mode)
        assert mode == 0o600
        return original_copyfileobj(source, destination, *args, **kwargs)

    monkeypatch.setattr(settings_module.os, "link", unsupported_hardlink)
    monkeypatch.setattr(settings_module.shutil, "copyfileobj", verify_private_destination)
    settings_module.write_settings({
        "theme": "light", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert len(observed_modes) == 3
    assert set(observed_modes) == {0o600}


def test_settings_backup_fails_safely_when_hardlink_and_copy_are_unavailable(monkeypatch, tmp_path):
    import errno
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    initial = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    assert initial.status_code == 200
    original_primary = settings_file.read_bytes()
    sidecar = settings_module.replacement_search_settings_path()
    original_policy = sidecar.read_bytes()

    def unsupported_hardlink(source, destination):
        raise OSError(errno.EOPNOTSUPP, "hard links are not supported")

    original_copyfile = settings_module.shutil.copyfile

    def unreadable_primary_copy(source, destination, *args, **kwargs):
        if Path(source.name) == settings_file:
            raise PermissionError("simulated unreadable root-owned settings file")
        return original_copyfileobj(source, destination, *args, **kwargs)

    monkeypatch.setattr(settings_module.os, "link", unsupported_hardlink)
    monkeypatch.setattr(settings_module.shutil, "copyfileobj", unreadable_primary_copy)
    updated = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert updated.status_code == 500
    assert settings_file.read_bytes() == original_primary
    assert sidecar.read_bytes() == original_policy
    assert client.get("/api/settings").json()["replacement_search_url"] == "https://old.example/search/{query}"



def test_incomplete_sidecar_rollback_warns_new_policy_may_remain_active(monkeypatch, tmp_path):
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    original_url = "https://old.example/search/{query}"
    updated_url = "https://new.example/search/{query}"
    saved = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": original_url,
    })
    assert saved.status_code == 200

    original_primary = settings_file.read_bytes()
    sidecar = settings_module.replacement_search_settings_path()
    original_sidecar = sidecar.read_bytes()
    real_write = settings_module._write_json_atomic
    real_replace = settings_module.os.replace

    def fail_primary_write(path, payload):
        if path == settings_file:
            raise OSError("simulated primary settings write failure")
        return real_write(path, payload)

    def fail_sidecar_restore(source, destination):
        if (
            Path(source).name.startswith(".mp3check-search-policy-backup-")
            and destination == sidecar
        ):
            raise OSError("simulated sidecar restore failure")
        return real_replace(source, destination)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary_write)
    monkeypatch.setattr(settings_module.os, "replace", fail_sidecar_restore)

    failed = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": updated_url,
    })
    assert failed.status_code == 500
    assert settings_file.read_bytes() == original_primary
    assert sidecar.read_bytes() != original_sidecar

    # The sidecar is authoritative, so the new provider can remain active
    # even though the PUT returned 500 and the primary file was restored.
    assert client.get("/api/settings").json()["replacement_search_url"] == updated_url

    retained = list(tmp_path.glob(".mp3check-search-policy-backup-*"))
    assert any(backup.read_bytes() == original_sidecar for backup in retained)
    detail = failed.json()["detail"].lower()
    assert "new settings may still be active" in detail
    assert "backup files were retained" in detail
    assert "manual recovery" in detail

def test_incomplete_rollback_preserves_warning_when_backup_lookup_fails(monkeypatch, tmp_path):
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))
    client = settings_client()
    saved = client.put("/api/settings", json={
        "theme": "dark", "advanced_mode": True, "max_workers": 2,
        "replacement_search_url": "https://old.example/search/{query}",
    })
    assert saved.status_code == 200

    real_write = settings_module._write_json_atomic
    real_replace = settings_module.os.replace
    real_exists = Path.exists
    backup_exists_calls = {}

    def fail_primary_write(path, payload):
        if path == settings_file:
            raise OSError("simulated primary settings write failure")
        return real_write(path, payload)

    def fail_primary_restore(source, destination):
        if Path(source).name.startswith(".mp3check-settings-backup-") and destination == settings_file:
            raise OSError("simulated primary restore failure")
        return real_replace(source, destination)

    def fail_backup_lookup_after_restore_attempt(path):
        if path.name.startswith(".mp3check-settings-backup-"):
            backup_exists_calls[path] = backup_exists_calls.get(path, 0) + 1
            if backup_exists_calls[path] >= 2:
                raise OSError("simulated backup metadata lookup failure")
        return real_exists(path)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary_write)
    monkeypatch.setattr(settings_module.os, "replace", fail_primary_restore)
    monkeypatch.setattr(Path, "exists", fail_backup_lookup_after_restore_attempt)

    failed = client.put("/api/settings", json={
        "theme": "light", "advanced_mode": False, "max_workers": 1,
        "replacement_search_url": "https://new.example/search/{query}",
    })
    assert failed.status_code == 500
    detail = failed.json()["detail"].lower()
    assert "rollback was incomplete" in detail
    assert "new settings may still be active" in detail
    assert "backup availability could not be verified" in detail
    assert "check the active settings" in detail

def test_incomplete_rollback_reports_no_backup_files_remain(monkeypatch, tmp_path):
    import json
    import pytest
    from fastapi import HTTPException
    from app import settings as settings_module

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "theme": "dark",
        "advanced_mode": True,
        "max_workers": 2,
        "replacement_search_url": "",
    }), encoding="utf-8")
    monkeypatch.setenv("MP3CHECK_SETTINGS", str(settings_file))

    sidecar = settings_module.replacement_search_settings_path()
    real_write = settings_module._write_json_atomic
    real_unlink = Path.unlink

    def fail_primary_write(path, payload):
        if path == settings_file:
            raise OSError("simulated primary settings write failure")
        return real_write(path, payload)

    def fail_new_sidecar_cleanup(path, *args, **kwargs):
        if path == sidecar:
            raise OSError("simulated sidecar cleanup failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(settings_module, "_write_json_atomic", fail_primary_write)
    monkeypatch.setattr(Path, "unlink", fail_new_sidecar_cleanup)

    with pytest.raises(HTTPException) as exc_info:
        settings_module.write_settings({
            "theme": "light",
            "advanced_mode": False,
            "max_workers": 1,
            "replacement_search_url": "https://new.example/search/{query}",
        })

    detail = exc_info.value.detail.lower()
    assert "rollback was incomplete" in detail
    assert "new settings may still be active" in detail
    assert "no backup files remain" in detail
    assert "check the active settings" in detail
