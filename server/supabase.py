"""Supabase client for Library feature."""

import os
import uuid
from typing import Any

from .logger import get_logger

log = get_logger("supabase")

try:
    from supabase import Client, create_client
except ImportError as exc:
    Client = Any
    create_client = None
    _SUPABASE_IMPORT_ERROR: str | None = str(exc)
else:
    _SUPABASE_IMPORT_ERROR = None

try:
    from storage3.exceptions import StorageException
except ImportError:
    _STORAGE_ERRORS: tuple[type[BaseException], ...] = (OSError, RuntimeError, ValueError)
else:
    _STORAGE_ERRORS = (OSError, RuntimeError, ValueError, StorageException)

_client: Any = None


def _validate_uuid(value: str, field_name: str) -> str:
    """Validate that a value is a strict UUID string to prevent path traversal or IDOR."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {field_name}: must be a valid UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"Invalid {field_name}: must be a valid UUID") from exc
    return str(parsed)


def get_supabase() -> Client:
    """Get or create Supabase client (lazy initialization)."""
    if create_client is None:
        raise RuntimeError(
            f"Supabase package is not installed: {_SUPABASE_IMPORT_ERROR}"
        )
    client = globals()["_client"]
    if client is None:
        url = os.environ.get("SUPABASE_URL")
        key = os.environ.get("SUPABASE_SERVICE_KEY")
        if not url or not key:
            raise RuntimeError(
                "SUPABASE_URL and SUPABASE_SERVICE_KEY environment variables required"
            )
        client = create_client(url, key)
        globals()["_client"] = client
    return client


def upload_audio(device_id: str, sample_id: str, wav_bytes: bytes) -> str:
    """Upload WAV to Supabase Storage, return public URL."""
    safe_device_id = _validate_uuid(device_id, "device_id")
    safe_sample_id = _validate_uuid(sample_id, "sample_id")
    client = get_supabase()
    path = f"samples/{safe_device_id}/{safe_sample_id}.wav"
    client.storage.from_("audio").upload(
        path,
        wav_bytes,
        {"content-type": "audio/wav"},
    )
    return client.storage.from_("audio").get_public_url(path)


def save_sample_metadata(data: dict) -> dict:
    """Insert sample metadata into database, return created row."""
    sanitized = dict(data)
    if "device_id" in sanitized:
        sanitized["device_id"] = _validate_uuid(sanitized["device_id"], "device_id")
    if "id" in sanitized:
        sanitized["id"] = _validate_uuid(sanitized["id"], "sample_id")
    client = get_supabase()
    result = client.table("samples").insert(sanitized).execute()
    return result.data[0]


def get_samples(device_id: str, limit: int = 20, offset: int = 0) -> tuple[list, int]:
    """Get samples for a device, returns (samples, total_count)."""
    safe_device_id = _validate_uuid(device_id, "device_id")
    offset = max(0, offset)
    limit = max(1, min(limit, 500))
    client = get_supabase()

    count_result = (
        client.table("samples")
        .select("id", count="exact")
        .eq("device_id", safe_device_id)
        .execute()
    )
    total = count_result.count or 0

    result = (
        client.table("samples")
        .select("*")
        .eq("device_id", safe_device_id)
        .order("created_at", desc=True)
        .range(offset, offset + limit - 1)
        .execute()
    )

    return result.data, total


def delete_sample(sample_id: str, device_id: str) -> bool:
    """Delete sample if owned by device_id, returns success."""
    safe_sample_id = _validate_uuid(sample_id, "sample_id")
    safe_device_id = _validate_uuid(device_id, "device_id")
    client = get_supabase()

    # Verify ownership without raising APIError when the row is missing
    sample = (
        client.table("samples")
        .select("*")
        .eq("id", safe_sample_id)
        .maybe_single()
        .execute()
    )
    if sample is None or not sample.data or sample.data.get("device_id") != safe_device_id:
        return False

    path = f"samples/{safe_device_id}/{safe_sample_id}.wav"
    try:
        client.storage.from_("audio").remove([path])
    except _STORAGE_ERRORS as exc:
        log.warning(f"Failed to remove storage audio {path}: {exc}")

    client.table("samples").delete().eq("id", safe_sample_id).execute()
    return True
