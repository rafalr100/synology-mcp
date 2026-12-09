"""Small private on-disk cache for inventory and DSM session state.

Cache values never include Vaultwarden passwords. Session IDs are sensitive too:
files are always created with mode 0600 below a private cache directory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def key_name(prefix: str, key: str) -> str:
    """Return a collision-resistant filename without exposing the NAS identifier."""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{digest}.json"


def _cache_dir() -> Path:
    custom = os.getenv("SYNOLOGY_CACHE_DIR", "").strip()
    return Path(custom).expanduser() if custom else Path.home() / ".cache" / "synology-mcp"


def read_json(name: str, ttl: float) -> dict[str, Any] | None:
    """Read a fresh JSON object, returning None on expiry or any cache error."""
    if ttl <= 0:
        return None
    path = _cache_dir() / name
    try:
        if time.time() - path.stat().st_mtime >= ttl:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def write_json(name: str, value: dict[str, Any], ttl: float) -> None:
    """Atomically write a cache entry without making cache failures fatal."""
    if ttl <= 0:
        return
    directory = _cache_dir()
    temporary: str | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
        fd, temporary = tempfile.mkstemp(prefix=f".{name}.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        path = directory / name
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        path.chmod(0o600)
    except OSError as exc:
        logger.warning("Unable to write Synology MCP cache '%s': %s", name, exc)
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def delete(name: str) -> None:
    """Invalidate one cache entry, ignoring an already absent file."""
    try:
        (_cache_dir() / name).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Unable to delete Synology MCP cache '%s': %s", name, exc)
