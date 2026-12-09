"""Multi-NAS device inventory and lazy Vaultwarden credential resolution."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from . import cache, config

logger = logging.getLogger(__name__)


@dataclass
class NasDevice:
    id: str
    label: str
    user: str
    url: str = ""
    quickconnect_id: str = ""
    password: str = ""
    vault_item: str = ""
    vault_agent: str = "alfred"
    device_id: str = ""
    otp_code: str = ""
    verify_ssl: bool = False


_devices: dict[str, NasDevice] = {}
_active_id: str | None = None
_loaded: bool = False
_secret_cache: dict[str, str] = {}


def _devices_file() -> Path:
    custom = os.getenv("SYNOLOGY_DEVICES_FILE", "").strip()
    if custom:
        return Path(custom)
    return Path(__file__).resolve().parent.parent / "config" / "devices.json"


def _parse_nas_uris(uris: list[str]) -> tuple[str, str]:
    """Extract (quickconnect_id, direct_url) from a list of Vaultwarden URIs."""
    direct_url = ""
    for raw in uris or []:
        u = (raw or "").strip()
        if not u:
            continue
        if "://" not in u:
            u = f"https://{u}"
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower()
        if not host:
            continue
        if host == "quickconnect.to" or host == "www.quickconnect.to":
            segs = [s for s in (parsed.path or "").split("/") if s]
            if segs:
                return segs[0], ""
        elif host == "quickconnect":
            segs = [s for s in (parsed.path or "").split("/") if s]
            if len(segs) >= 2 and segs[0].lower() == "to":
                return segs[1], ""
        elif host.endswith(".quickconnect.to"):
            qc_id = host.split(".")[0]
            if qc_id:
                return qc_id, ""
        elif parsed.scheme in ("http", "https") and not direct_url:
            direct_url = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    return "", direct_url


def _slugify_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "nas"


INVENTORY_CACHE_TTL = float(os.getenv("SYNOLOGY_INVENTORY_CACHE_TTL", "900"))
_INVENTORY_DEVICE_FIELDS = (
    "id",
    "label",
    "user",
    "url",
    "quickconnect_id",
    "vault_item",
    "vault_agent",
    "verify_ssl",
)


def _inventory_cache_name(vault_agent: str) -> str:
    return cache.key_name("inventory", vault_agent)


def _cached_vault_devices(vault_agent: str) -> list[NasDevice] | None:
    payload = cache.read_json(_inventory_cache_name(vault_agent), INVENTORY_CACHE_TTL)
    if payload is None or not isinstance(payload.get("devices"), list):
        return None
    try:
        return [
            NasDevice(**{field: row[field] for field in _INVENTORY_DEVICE_FIELDS})
            for row in payload["devices"]
        ]
    except (KeyError, TypeError):
        return None


def _cache_vault_devices(vault_agent: str, found: list[NasDevice]) -> None:
    # Whitelist fields explicitly: passwords and other secrets must never reach disk.
    rows = [
        {field: getattr(dev, field) for field in _INVENTORY_DEVICE_FIELDS}
        for dev in found
    ]
    cache.write_json(
        _inventory_cache_name(vault_agent),
        {"devices": rows},
        INVENTORY_CACHE_TTL,
    )


def _load_vault_devices(vault_agent: str = "alfred", sync: bool = False) -> list[NasDevice]:
    """Discover Synology NAS entries ('NAS *') from Vaultwarden via bw-agent."""
    if os.getenv("SYNOLOGY_VAULT_DISCOVERY", "1").strip().lower() in ("0", "false", "no"):
        return []
    if not sync:
        cached = _cached_vault_devices(vault_agent)
        if cached is not None:
            return cached
    bw_bin = Path.home() / "agents" / "bw-agent"
    if not bw_bin.exists():
        return []
    try:
        if sync:
            subprocess.run(
                [str(bw_bin), vault_agent, "sync"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        proc = subprocess.run(
            [str(bw_bin), vault_agent, "list-names"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            logger.warning("bw-agent list-names failed (rc=%s)", proc.returncode)
            return []
        items = json.loads(proc.stdout)
    except Exception as exc:
        logger.warning("Vaultwarden NAS discovery failed: %s", exc)
        return []

    found: list[NasDevice] = []
    for it in items:
        name = (it.get("name") or "").strip()
        if not re.match(r"^NAS[\s_-]", name, re.IGNORECASE):
            continue
        user = (it.get("username") or "").strip()
        if not user:
            continue
        qc_id, direct_url = _parse_nas_uris(it.get("uris") or [])
        if not qc_id and not direct_url:
            continue
        dev_id = qc_id.lower() if qc_id else _slugify_id(name)
        found.append(
            NasDevice(
                id=dev_id,
                label=name,
                user=user,
                url=direct_url,
                quickconnect_id=qc_id,
                vault_item=it.get("id") or name,
                vault_agent=vault_agent,
                verify_ssl=False,
            )
        )
    _cache_vault_devices(vault_agent, found)
    return found


def load_devices(force: bool = False, sync_vault: bool = False) -> dict[str, NasDevice]:
    global _devices, _active_id, _loaded
    if _loaded and not force:
        return _devices

    prev_active = _active_id
    _devices = {}
    path = _devices_file()
    default_id: str | None = None

    if path.exists():
        raw = json.loads(path.read_text())
        default_id = raw.get("default")
        for item in raw.get("devices", []):
            dev = NasDevice(
                id=item["id"],
                label=item.get("label", item["id"]),
                user=item["user"],
                url=item.get("url", "").rstrip("/"),
                quickconnect_id=item.get("quickconnect_id", ""),
                password=item.get("password", ""),
                vault_item=item.get("vault_item", ""),
                vault_agent=item.get("vault_agent", "alfred"),
                device_id=item.get("device_id", ""),
                otp_code=item.get("otp_code", ""),
                verify_ssl=bool(item.get("verify_ssl", False)),
            )
            _devices[dev.id] = dev
    else:
        # Backward-compatible single-NAS mode via environment variables
        qc = os.getenv("SYNOLOGY_QUICKCONNECT_ID", "").strip()
        _devices["default"] = NasDevice(
            id="default",
            label="Default NAS",
            user=config.USER,
            url="" if qc else config.URL,
            quickconnect_id=qc,
            password=config.PASSWORD,
            device_id=config.DEVICE_ID,
            otp_code=config.OTP_CODE,
            verify_ssl=config.VERIFY_SSL,
        )
        default_id = "default"

    # Merge Vaultwarden-discovered NAS entries without overriding explicit devices.json entries
    existing_vault_items = {d.vault_item for d in _devices.values() if d.vault_item}
    vault_agent = os.getenv("SYNOLOGY_VAULT_AGENT", "alfred").strip() or "alfred"
    for vdev in _load_vault_devices(vault_agent=vault_agent, sync=sync_vault):
        if vdev.id in _devices or (vdev.vault_item and vdev.vault_item in existing_vault_items):
            continue
        _devices[vdev.id] = vdev

    if prev_active and prev_active in _devices:
        _active_id = prev_active
    elif default_id and default_id in _devices:
        _active_id = default_id
    elif _devices:
        _active_id = next(iter(_devices))
    else:
        _active_id = None

    _loaded = True
    return _devices


def get_active_device() -> NasDevice:
    devs = load_devices()
    if not _active_id or _active_id not in devs:
        raise RuntimeError("No Synology NAS configured in config/devices.json or environment.")
    return devs[_active_id]


def select_device(nas_id: str) -> NasDevice:
    global _active_id
    devs = load_devices()
    if nas_id not in devs:
        available = ", ".join(sorted(devs.keys()))
        raise RuntimeError(f"Unknown NAS '{nas_id}'. Available: {available}")
    _active_id = nas_id
    return devs[nas_id]


def resolve_password(dev: NasDevice) -> str:
    if dev.password:
        return dev.password
    if dev.id in _secret_cache:
        return _secret_cache[dev.id]
    if dev.vault_item:
        bw_bin = str(Path.home() / "agents" / "bw-agent")
        proc = subprocess.run(
            [
                bw_bin,
                dev.vault_agent,
                "exec",
                dev.vault_item,
                "python3",
                "-c",
                "import os,sys; sys.stdout.write(os.environ.get('BW_SECRET',''))",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise RuntimeError(
                f"Failed to retrieve password from Vaultwarden for NAS '{dev.id}'"
            )
        _secret_cache[dev.id] = proc.stdout
        return proc.stdout
    raise RuntimeError(f"No password or vault_item configured for NAS '{dev.id}'")
