import os
import uuid
from pathlib import Path


def normalize_device_id(value: str) -> str:
    return uuid.UUID(value.strip()).hex


def load_or_create_device_id(data_dir: Path) -> str:
    configured = os.environ.get("SOTA_DEVICE_ID")
    if configured:
        return normalize_device_id(configured)

    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "device_id"
    if path.exists():
        return normalize_device_id(path.read_text(encoding="ascii"))

    value = uuid.uuid4().hex
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(value)
    except FileExistsError:
        return normalize_device_id(path.read_text(encoding="ascii"))
    return value
