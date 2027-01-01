"""Persistent, deliberately small application settings for MP3Check."""
import ipaddress
import json
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, conint, validator

_DEFAULTS = {"theme": "system", "advanced_mode": False, "max_workers": 1, "replacement_search_url": ""}
_LOCK = threading.RLock()
_LOGGER = logging.getLogger(__name__)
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
    try:
        template_parts = urlsplit(value)
        # Substitutions may affect search terms, never the provider origin.
        if any("{" + token + "}" in template_parts.netloc for token in tokens):
            return False
        expanded = re.sub(r"\{(artist|album|track|query)\}", "token", value)
        parsed = urlsplit(expanded)
        parsed.port  # Accessing port validates malformed and out-of-range values.
        hostname = parsed.hostname or ""
        if parsed.scheme != "https" or not hostname or parsed.username is not None or parsed.password is not None:
            return False
        if "%" in hostname:
            return False
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            # Reject malformed IPv4 literals rather than treating them as DNS
            # names, and require a non-numeric DNS suffix.
            if re.fullmatch(r"[0-9.]+", hostname):
                return False
            hostname = hostname.rstrip(".")
            if not hostname or len(hostname) > 253:
                return False
            labels = hostname.split(".")
            if len(labels) < 2 or labels[-1].isdigit():
                return False
            try:
                for label in labels:
                    ascii_label = label.encode("idna").decode("ascii")
                    if (
                        not ascii_label or len(ascii_label) > 63
                        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", ascii_label)
                    ):
                        return False
                    if ascii_label.lower().startswith("xn--"):
                        ascii_label.encode("ascii").decode("idna")
            except UnicodeError:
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


def replacement_search_policy_marker_path() -> Path:
    # This marker records that a policy was explicitly persisted. If a
    # rollback strips the primary key and the sidecar is later lost, fail
    # closed instead of silently restoring the Monochrome default.
    path = settings_path()
    return path.with_name(f"{path.stem}.replacement-search-configured")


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
        primary_policy_persisted = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = dict(_DEFAULTS)
            primary_policy_persisted = False
        except (OSError, ValueError):
            raise HTTPException(500, "Settings file could not be read; check the persistent data volume.")
        if not isinstance(data, dict):
            raise HTTPException(500, "Settings file has an invalid format.")
        # Prefer the sidecar value so legacy app versions can rewrite the
        # general settings file without resetting the external-search policy.
        primary_policy_key_present = primary_policy_persisted and "replacement_search_url" in data
        primary_policy = data.get("replacement_search_url")
        if isinstance(primary_policy, str):
            primary_policy = primary_policy.strip()
        primary_policy_valid = primary_policy_key_present and valid_search_url_template(primary_policy)
        sidecar_unusable = False
        sidecar_missing = False
        sidecar_path = replacement_search_settings_path()
        try:
            sidecar_path.lstat()
            sidecar_present = True
        except FileNotFoundError:
            sidecar_present = False
        except OSError:
            sidecar_present = True
        try:
            search_data = json.loads(sidecar_path.read_text(encoding="utf-8"))
            if isinstance(search_data, dict) and valid_search_url_template(search_data.get("replacement_search_url")):
                data["replacement_search_url"] = search_data["replacement_search_url"]
            else:
                sidecar_unusable = True
        except FileNotFoundError:
            sidecar_missing = True
        except (OSError, ValueError):
            sidecar_unusable = True
        marker = replacement_search_policy_marker_path()
        try:
            marker.lstat()
            policy_was_configured = True
        except FileNotFoundError:
            policy_was_configured = False
        except OSError:
            policy_was_configured = True
        if not policy_was_configured and (sidecar_present or primary_policy_key_present):
            # Upgrade existing installations: a persisted primary policy key
            # or any existing sidecar proves this is not first-time migration.
            # Persist the marker before a later rollback can strip the key.
            try:
                _ensure_search_sidecar_is_not_database(marker)
                _write_json_atomic(marker, {"configured": True})
            except (HTTPException, OSError):
                # Reading remains available if the data volume is temporarily
                # read-only; a later request can retry this best-effort migration.
                pass
        if sidecar_unusable or (sidecar_missing and policy_was_configured):
            # Never silently re-enable outbound search when an existing policy
            # sidecar is damaged and no valid persisted policy can be recovered.
            data["replacement_search_url"] = primary_policy if primary_policy_valid else ""
        if "replacement_search_url" not in data:
            replacement_search_url = _DEFAULTS["replacement_search_url"]
        else:
            replacement_search_url = data["replacement_search_url"]
            if isinstance(replacement_search_url, str):
                replacement_search_url = replacement_search_url.strip()
            if not valid_search_url_template(replacement_search_url):
                replacement_search_url = ""
        return {
            "theme": data.get("theme") if data.get("theme") in ("system", "light", "dark") else _DEFAULTS["theme"],
            "advanced_mode": data.get("advanced_mode") if isinstance(data.get("advanced_mode"), bool) else False,
            "max_workers": data.get("max_workers") if isinstance(data.get("max_workers"), int) and not isinstance(data.get("max_workers"), bool) and 1 <= data.get("max_workers") <= 4 else 1,
            "replacement_search_url": replacement_search_url,
        }


def _ensure_search_sidecar_is_not_database(sidecar: Path) -> None:
    database = Path(os.environ.get("MP3CHECK_DB", "/data/mp3check.db"))
    try:
        if sidecar.resolve() == database.resolve():
            raise HTTPException(500, "Replacement-search settings path conflicts with the library database.")
        if sidecar.exists() and database.exists() and os.path.samefile(sidecar, database):
            raise HTTPException(500, "Replacement-search settings path conflicts with the library database.")
    except OSError:
        raise HTTPException(500, "Could not safely verify the replacement-search settings path.")


def write_settings(settings: dict, *, persist_search_policy: bool = True) -> dict:
    path = settings_path()
    payload = {
        "theme": settings["theme"],
        "advanced_mode": settings["advanced_mode"],
        "max_workers": settings["max_workers"],
        "replacement_search_url": settings.get("replacement_search_url", _DEFAULTS["replacement_search_url"]),
    }
    sidecar = replacement_search_settings_path()
    marker = replacement_search_policy_marker_path()
    if persist_search_policy:
        if path.resolve() == sidecar.resolve() or path.resolve() == marker.resolve() or sidecar.resolve() == marker.resolve():
            raise HTTPException(500, "Settings, replacement-search sidecar, and policy marker must use different files.")
        _ensure_search_sidecar_is_not_database(sidecar)
        _ensure_search_sidecar_is_not_database(marker)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        primary_existed = path.exists()
        sidecar_existed = persist_search_policy and sidecar.exists()
        marker_existed = persist_search_policy and marker.exists()
        primary_backup = None
        sidecar_backup = None
        marker_backup = None

        def make_backup(source: Path, prefix: str) -> Path:
            fd, backup_name = tempfile.mkstemp(prefix=prefix, dir=str(source.parent))
            os.close(fd)
            backup = Path(backup_name)
            try:
                # A hard link needs a destination path that does not exist.
                backup.unlink()
                try:
                    os.link(source, backup)
                except OSError as link_error:
                    # Recreate the destination with private permissions before
                    # copying. copyfileobj writes through this already-open 0600
                    # file descriptor without exposing source permissions.
                    try:
                        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                        with os.fdopen(fd, "wb") as destination_stream, source.open("rb") as source_stream:
                            shutil.copyfileobj(source_stream, destination_stream)
                            destination_stream.flush()
                            os.fsync(destination_stream.fileno())
                    except OSError as copy_error:
                        raise copy_error from link_error
                return backup
            except BaseException:
                backup.unlink(missing_ok=True)
                raise

        def restore_backup(backup: Path | None, target: Path, existed: bool) -> bool:
            try:
                if backup is not None and backup.exists():
                    os.replace(backup, target)
                elif not existed:
                    target.unlink(missing_ok=True)
                return True
            except OSError:
                _LOGGER.exception("Could not restore settings backup %s to %s; backup retained for recovery", backup, target)
                return False

        try:
            if primary_existed:
                primary_backup = make_backup(path, ".mp3check-settings-backup-")
            if sidecar_existed:
                sidecar_backup = make_backup(sidecar, ".mp3check-search-policy-backup-")
            if marker_existed:
                marker_backup = make_backup(marker, ".mp3check-search-policy-marker-backup-")
        except OSError:
            for backup, original in (
                (primary_backup, path),
                (sidecar_backup, sidecar),
                (marker_backup, marker),
            ):
                if backup is None:
                    continue
                backup.unlink(missing_ok=True)
            raise HTTPException(500, "Settings could not be safely backed up; check the persistent data volume.")

        preserve_backups = False
        write_succeeded = False
        try:
            if persist_search_policy:
                _write_json_atomic(marker, {"configured": True})
                _write_json_atomic(
                    sidecar,
                    {"replacement_search_url": payload["replacement_search_url"]},
                )
            disk_payload = dict(payload)
            if not persist_search_policy:
                # A legacy tab may save theme/workers before any replacement
                # policy has ever been explicitly configured. Do not write
                # the default into the primary file: its presence is used to
                # distinguish a configured policy from a fresh installation.
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(existing, dict) or "replacement_search_url" not in existing:
                        disk_payload.pop("replacement_search_url", None)
                except (OSError, ValueError):
                    disk_payload.pop("replacement_search_url", None)
            _write_json_atomic(path, disk_payload)
            write_succeeded = True
        except OSError:
            restored = restore_backup(primary_backup, path, primary_existed)
            if persist_search_policy:
                restored = restore_backup(sidecar_backup, sidecar, sidecar_existed) and restored
                restored = restore_backup(marker_backup, marker, marker_existed) and restored
            preserve_backups = not restored
            if preserve_backups:
                try:
                    retained_backups = any(
                        backup is not None and backup.exists()
                        for backup in (primary_backup, sidecar_backup, marker_backup)
                    )
                except OSError:
                    recovery_detail = (
                        "Backup availability could not be verified because the filesystem "
                        "reported an error; check the active settings and inspect the persistent "
                        "data volume before retrying."
                    )
                else:
                    recovery_detail = (
                        "Backup files were retained on the persistent data volume for manual recovery."
                        if retained_backups
                        else "No backup files from this save remain on the persistent data volume; check the active settings before retrying."
                    )
                raise HTTPException(
                    500,
                    "Settings rollback was incomplete; one or more new settings may still be active. "
                    + recovery_detail,
                )
            raise HTTPException(500, "Settings could not be saved; check the persistent data volume.")
        except BaseException:
            # Also restore on cancellation/interruption exceptions. A process
            # kill cannot be caught, but atomic replace leaves no rename gap.
            restored = restore_backup(primary_backup, path, primary_existed)
            if persist_search_policy:
                restored = restore_backup(sidecar_backup, sidecar, sidecar_existed) and restored
                restored = restore_backup(marker_backup, marker, marker_existed) and restored
            preserve_backups = not restored
            raise
        finally:
            # On successful writes backups are disposable. After a failed
            # rollback, keep every remaining copy for manual recovery.
            if write_succeeded or not preserve_backups:
                for backup in (primary_backup, sidecar_backup, marker_backup):
                    if backup is not None:
                        try:
                            backup.unlink(missing_ok=True)
                        except OSError:
                            _LOGGER.exception("Could not remove temporary settings backup %s", backup)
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
        if value is None:
            raise ValueError("Replacement search URL must be HTTPS and may use only {artist}, {album}, {track}, and {query}.")
        value = value.strip()
        if not valid_search_url_template(value):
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
            update = body.dict(exclude_unset=True)
            policy_recovery_required = False
            try:
                settings = read_settings()
            except HTTPException:
                # A complete PUT is also the recovery path for malformed or
                # unreadable legacy settings.json files. Never infer an enabled
                # provider from a corrupt primary file.
                policy_recovery_required = True
                settings = dict(_DEFAULTS)
                settings["replacement_search_url"] = ""
                try:
                    stored_policy = json.loads(replacement_search_settings_path().read_text(encoding="utf-8"))
                    policy = stored_policy.get("replacement_search_url") if isinstance(stored_policy, dict) else None
                    settings["replacement_search_url"] = policy if valid_search_url_template(policy) else ""
                except (OSError, ValueError):
                    settings["replacement_search_url"] = ""
            settings.update(update)
            return write_settings(
                settings,
                persist_search_policy=("replacement_search_url" in update or policy_recovery_required),
            )

    return router
