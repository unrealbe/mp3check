"""Persistent, deliberately small application settings for MP3Check."""
import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, conint

_DEFAULTS = {"theme": "system", "advanced_mode": False, "max_workers": 1}
_LOCK = threading.RLock()


def settings_path() -> Path:
    configured = os.environ.get("MP3CHECK_SETTINGS")
    if configured:
        return Path(configured)
    database = Path(os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    return database.parent / "settings.json"


def read_settings() -> dict:
    path = settings_path()
    with _LOCK:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return dict(_DEFAULTS)
        except (OSError, ValueError):
            raise HTTPException(500, "Settings file could not be read; check the persistent data volume.")
        if not isinstance(data, dict):
            raise HTTPException(500, "Settings file has an invalid format.")
        return {
            "theme": data.get("theme") if data.get("theme") in ("system", "light", "dark") else _DEFAULTS["theme"],
            "advanced_mode": data.get("advanced_mode") if isinstance(data.get("advanced_mode"), bool) else False,
            "max_workers": data.get("max_workers") if isinstance(data.get("max_workers"), int) and not isinstance(data.get("max_workers"), bool) and 1 <= data.get("max_workers") <= 4 else 1,
        }


def write_settings(settings: dict) -> dict:
    path = settings_path()
    payload = {
        "theme": settings["theme"],
        "advanced_mode": settings["advanced_mode"],
        "max_workers": settings["max_workers"],
    }
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".mp3check-settings-", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError:
            raise HTTPException(500, "Settings could not be saved; check the persistent data volume.")
    return payload


class SettingsUpdate(BaseModel):
    class Config:
        extra = "forbid"

    theme: Literal["system", "light", "dark"] = "system"
    advanced_mode: bool = False
    max_workers: conint(ge=1, le=4) = 1


def make_router() -> APIRouter:
    router = APIRouter(prefix="/api/settings", tags=["settings"])

    @router.get("")
    def get_settings():
        return read_settings()

    @router.put("")
    def update_settings(body: SettingsUpdate):
        return write_settings(body.dict())

    return router
