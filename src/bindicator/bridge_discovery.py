"""Find Hue Bridges on the LAN using the _hue._tcp.local. mDNS service."""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import requests
import logging
import threading
import time
from typing import Any

from zeroconf import IPVersion, ServiceBrowser, ServiceListener, Zeroconf

from .app import BindicatorError

LOG = logging.getLogger("bindicator")
SERVICE = "_hue._tcp.local."


class _HueListener(ServiceListener):
    def __init__(self):
        self.found: list[dict[str, str]] = []
        self.lock = threading.Lock()

    def add_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
        info = zc.get_service_info(service_type, name, timeout=1500)
        if not info:
            return
        addresses = info.parsed_addresses()
        ipv4 = [address for address in addresses if ":" not in address]
        if not ipv4:
            return
        props = {
            k.decode("utf-8", "replace").lower(): v.decode("utf-8", "replace")
            for k, v in info.properties.items()
            if isinstance(k, bytes) and isinstance(v, bytes)
        }
        candidate = {
            "host": ipv4[0],
            "id": props.get("bridgeid", "").upper(),
            "name": name.split("._hue._tcp.", 1)[0],
            "source": "mDNS",
        }
        with self.lock:
            if not any(
                (candidate["id"] and e["id"] == candidate["id"])
                or e["host"] == candidate["host"]
                for e in self.found
            ):
                self.found.append(candidate)

    def remove_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
        pass

    def update_service(self, zc: Zeroconf, service_type: str, name: str) -> None:
        self.add_service(zc, service_type, name)


def friendly_bridge_name(candidate: dict) -> str | None:
    """Read public local Hue configuration without sending any credentials."""
    try:
        address = ipaddress.IPv4Address(candidate["host"])
        if not any(address in ipaddress.IPv4Network(net) for net in
                   ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
            return None
        # Hue's local certificate is not generally trusted for its IP.
        # Only public metadata is requested; never send keys or follow redirects.
        with requests.Session() as session:
            session.trust_env = False
            with session.get(f"https://{address}/api/config", verify=False,
                             allow_redirects=False, timeout=(2, 2)) as response:
                if response.status_code != 200:
                    return None
                data = response.json()
        if not isinstance(data, dict):
            return None
        expected = candidate.get("id", "").upper()
        actual = data.get("bridgeid", "")
        if not isinstance(actual, str) or not re.fullmatch(r"[0-9A-Fa-f]{16}", actual):
            return None
        if expected and expected != actual.upper():
            return None
        name = data.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 128:
            return None
        name = name.strip()
        if any(not char.isprintable() for char in name):
            return None
        # Factory names are not useful user-assigned labels.
        if re.fullmatch(r"(?:philips\s+)?hue(?:\s+bridge)?(?:\s*[- ]\s*[0-9a-f]{4,16})?",
                        name, re.IGNORECASE):
            return None
        return name
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


def suggested_bridge_name(candidate: dict, configured: dict) -> str:
    """Prefer a friendly label; keep existing aliases and avoid collisions."""
    existing = candidate.get("configured_as")
    if existing:
        return existing
    label = candidate.get("friendly_name", "")
    ascii_label = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "_", ascii_label.lower()).strip("_")[:48]
    if not base:
        base = "bridge"
    elif not base[0].isalpha():
        base = "bridge_" + base
    suggestion = base
    number = 2
    while suggestion in configured:
        suggestion = f"{base}_{number}"
        number += 1
    return suggestion


def discover_bridges(duration: float = 4.0) -> list[dict[str, str]]:
    """Return mDNS announcements. No Hue cloud call or credentials needed."""
    listener = _HueListener()
    try:
        with Zeroconf(ip_version=IPVersion.V4Only) as zc:
            browser = ServiceBrowser(zc, SERVICE, listener=listener)
            try:
                time.sleep(duration)
            finally:
                browser.cancel()
    except (OSError, ValueError) as exc:
        raise BindicatorError(f"Could not discover Hue Bridges using mDNS: {exc}") from exc
    # Resolve labels after the browser stops, not on the mDNS callback thread.
    if listener.found:
        with ThreadPoolExecutor(max_workers=4) as executor:
            for candidate, friendly in zip(listener.found, executor.map(friendly_bridge_name, listener.found)):
                if friendly:
                    candidate["friendly_name"] = friendly
    return sorted(listener.found, key=lambda item: (item.get("friendly_name", item["name"]), item["host"]))


def bridge_name(candidate: dict, configured: dict) -> str | None:
    """Prefer stable Bridge ID; fall back to matching configured LAN IP."""
    bridge_id = candidate.get("id", "").upper()
    if bridge_id:
        for name, bridge in configured.items():
            if str(bridge.get("id", "")).upper() == bridge_id:
                return name
    for name, bridge in configured.items():
        if bridge.get("host") == candidate.get("host"):
            # Refuse to match different known Bridge IDs even if IPs got reused.
            existing_id = str(bridge.get("id", "")).upper()
            if existing_id and bridge_id and existing_id != bridge_id:
                continue
            return name
    return None


def available_bridges(configured: dict, discovered: list[dict]) -> list[dict]:
    """Merge mDNS discoveries and configured hosts without duplicating Bridges."""
    results = []
    matched = set()
    reserved = dict(configured)
    for item in discovered:
        candidate = dict(item)
        name = bridge_name(candidate, configured)
        if name:
            candidate["configured_as"] = name
            matched.add(name)
        candidate["name"] = candidate.get("friendly_name") or name or candidate["name"]
        candidate["suggested_name"] = suggested_bridge_name(candidate, reserved)
        reserved[candidate["suggested_name"]] = {}
        results.append(candidate)
    for name, bridge in configured.items():
        if name in matched:
            continue
        results.append({
            "host": bridge["host"],
            "id": str(bridge.get("id", "")).upper(),
            "name": name,
            "source": "config (not discovered via mDNS)",
            "configured_as": name,
            "suggested_name": name,
        })
    return results
