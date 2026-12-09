"""Persistent RIDI device identity, shared with the ridiapk Python client."""

from __future__ import annotations

import os
import pathlib
import uuid


def device_id_file() -> pathlib.Path:
    return pathlib.Path.home() / ".config" / "ridi-python" / "device_id"


def save_device_id(value: str) -> str:
    value = value.strip()
    uuid.UUID(value)

    path = device_id_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    old_umask = os.umask(0o077)
    try:
        path.write_text(value + "\n", encoding="utf-8")
        path.chmod(0o600)
    finally:
        os.umask(old_umask)
    return value


def get_device_id() -> str:
    path = device_id_file()
    try:
        value = path.read_text(encoding="utf-8").strip()
        uuid.UUID(value)
        return value
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        pass

    value = str(uuid.uuid4())
    return save_device_id(value)


def resolve_device_id(preferred: str = "") -> str:
    """Reuse ridiapk's ID, or seed its shared file from an existing app setting."""
    path = device_id_file()
    if path.exists():
        return get_device_id()
    if preferred:
        try:
            return save_device_id(preferred)
        except (ValueError, OSError):
            pass
    return get_device_id()
