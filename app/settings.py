"""Persistent, deliberately small application settings for MP3Check."""
import ipaddress
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, conint, validator

_DEFAULTS = {"theme": "system", "advanced_mode": False, "max_workers": 1, "replacement_search_url": "https://monochrome.tf/search/{query}"}
_LOCK = threading.RLock()
_SEARCH_PLACEHOLDERS = {"artist", "album", "track", "query"}


def valid_search_url_template(value: str) -> bool:
    """Accept an HTTPS URL with only the documented substitution tokens."""
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
        return False
    if value == "":
        return True
    tokens = re.findall(r"\{([^{}]+)\}", value)
    stripped = re.sub(r"\{[^{}]+\}", "", value)
    if "{" in stripped or "}" in stripped or any(token not in _SEARCH_PLACEHOLDERS for token in tokens):
        return False
    expanded = re.sub(r"\{(artist|album|track|query)\}", "token", value)
    try:
        parsed = urlsplit(expanded)
        parsed.port  # Accessing port validates malformed and out-of-range values.
        hostname = parsed.hostname or ""
        if parsed.scheme != "https" or not hostname or parsed.username is not None or parsed.password is not None:
            return False
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            hostname = hostname.rstrip(".")
            if not hostname or len(hostname) > 253:
                return False
            labels = hostname.split(".")
            if any(
                not label or len(label) > 63
                or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
                for label in labels
            ):
                return False
        return True
    except ValueError:
        return False



def settings_path() -> Path:
    configured = os.environ.get("MP3CHECK_SETTINGS")
    if configured:
        return Path(configured)
    database = Path(os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    return database.parent / "settings.json"


def replacement_search_settings_path() -> Path:
    # Keep this policy separate so older app versions cannot erase it when
    # rewriting the legacy settings.json file during rollback.
    path = settings_path()
    return path.with_name(f"{path.stem}.replacement-search.json")


def _write_json_atomic(path: Path, payload: dict) -> None:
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


def _read_optional_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_file(path: Path, content: bytes | None) -> None:
    if content is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mp3check-settings-rollback-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_settings() -> dict:
    path = settings_path()
    with _LOCK:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = dict(_DEFAULTS)
        except (OSError, ValueError):
            raise HTTPException(500, "Settings file could not be read; check the persistent data volume.")
        if not isinstance(data, dict):
            raise HTTPException(500, "Settings file has an invalid format.")
        # Prefer the sidecar value so legacy app versions can rewrite the
        # general settings file without resetting the external-search policy.
        try:
            search_data = json.loads(replacement_search_settings_path().read_text(encoding="utf-8"))
            if isinstance(search_data, dict) and valid_search_url_template(search_data.get("replacement_search_url")):
                data["replacement_search_url"] = search_data["replacement_search_url"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            # Keep unrelated settings usable if the optional policy sidecar
            # is damaged. The primary file remains the recovery fallback;
            # an explicit replacement_search_url update can repair the sidecar.
            pass
        return {
            "theme": data.get("theme") if data.get("theme") in ("system", "light", "dark") else _DEFAULTS["theme"],
            "advanced_mode": data.get("advanced_mode") if isinstance(data.get("advanced_mode"), bool) else False,
            "max_workers": data.get("max_workers") if isinstance(data.get("max_workers"), int) and not isinstance(data.get("max_workers"), bool) and 1 <= data.get("max_workers") <= 4 else 1,
            "replacement_search_url": data.get("replacement_search_url", _DEFAULTS["replacement_search_url"]) if valid_search_url_template(data.get("replacement_search_url", _DEFAULTS["replacement_search_url"])) else _DEFAULTS["replacement_search_url"],
        }


def write_settings(settings: dict, *, persist_search_policy: bool = True) -> dict:
    path = settings_path()
    payload = {
        "theme": settings["theme"],
        "advanced_mode": settings["advanced_mode"],
        "max_workers": settings["max_workers"],
        "replacement_search_url": settings.get("replacement_search_url", _DEFAULTS["replacement_search_url"]),
    }
    sidecar = replacement_search_settings_path()
    if persist_search_policy and path == sidecar:
        raise HTTPException(500, "Settings and replacement-search sidecar must use different files.")
    with _LOCK:
        previous_primary = _read_optional_bytes(path)
        previous_sidecar = _read_optional_bytes(sidecar) if persist_search_policy else None
        try:
            # Commit the authoritative policy sidecar first. If the process is
            # interrupted between replacements, the requested provider is
            # already effective; ordinary settings remain independently valid.
            if persist_search_policy:
                _write_json_atomic(
                    sidecar,
                    {"replacement_search_url": payload["replacement_search_url"]},
                )
            _write_json_atomic(path, payload)
        except OSError:
            # The two files form one logical settings update. Restore both if
            # either atomic replacement fails, including the previously
            # authoritative sidecar value.
            targets = [(path, previous_primary)]
            if persist_search_policy:
                targets.append((sidecar, previous_sidecar))
            for target, previous in targets:
                try:
                    _restore_file(target, previous)
                except OSError:
                    pass
            raise HTTPException(500, "Settings could not be saved; check the persistent data volume.")
    return payload


class SettingsUpdate(BaseModel):
    class Config:
        extra = "forbid"

    theme: Literal["system", "light", "dark"] = "system"
    advanced_mode: bool = False
    max_workers: conint(ge=1, le=4) = 1
    replacement_search_url: str | None = Field(default=None, max_length=2048)

    @validator("replacement_search_url")
    def validate_replacement_search_url(cls, value):
        if value is None or not valid_search_url_template(value):
            raise ValueError("Replacement search URL must be HTTPS and may use only {artist}, {album}, {track}, and {query}.")
        return value


def make_router() -> APIRouter:
    router = APIRouter(prefix="/api/settings", tags=["settings"])

    @router.get("")
    def get_settings():
        return read_settings()

    @router.put("")
    def update_settings(body: SettingsUpdate):
        # Older open browser tabs omit replacement_search_url. Preserve the
        # stored provider instead of silently resetting a user choice.
        with _LOCK:
            settings = read_settings()
            update = body.dict(exclude_unset=True)
            settings.update(update)
            return write_settings(
                settings,
                persist_search_policy="replacement_search_url" in update,
            )

    return router
