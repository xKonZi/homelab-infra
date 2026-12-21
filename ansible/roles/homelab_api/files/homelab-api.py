#!/usr/bin/env python3
# Managed by Ansible (homelab-infra, role: homelab_api)
"""Lightweight Unix-socket REST API for homelab status, Tailscale devices, and WoL."""

from __future__ import annotations

import datetime as dt
import hmac
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

WARSAW_TZ = ZoneInfo("Europe/Warsaw")
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")

AC_PATH = Path("/sys/class/power_supply/ACAD/uevent")
BAT_PATH = Path("/sys/class/power_supply/BAT1/uevent")
MEMINFO_PATH = Path("/proc/meminfo")
UPTIME_PATH = Path("/proc/uptime")


def parse_bool_param(values: list[str], default: bool) -> bool:
    """Parse boolean query string parameter."""
    if not values:
        return default
    raw = values[-1].strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def parse_uevent(path: Path) -> dict[str, str]:
    """Parse a sysfs uevent file into a key-value mapping."""
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            data[key.strip()] = value.strip()
    return data


def read_meminfo() -> dict[str, Any]:
    """Read MemTotal and MemAvailable from /proc/meminfo."""
    mem_kb: dict[str, int] = {}
    if MEMINFO_PATH.is_file():
        for line in MEMINFO_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            if ":" in line:
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    mem_kb[key.strip()] = int(parts[0])

    total_gib = round(mem_kb.get("MemTotal", 0) / (1024 * 1024), 1)
    avail_gib = round(mem_kb.get("MemAvailable", 0) / (1024 * 1024), 1)
    return {
        "total_gib": total_gib,
        "available_gib": avail_gib,
        "summary": f"{avail_gib} / {total_gib} GiB wolne" if total_gib > 0 else "brak danych",
    }


def read_disks() -> dict[str, Any]:
    """Inspect root and /srv disk usage percentages."""
    usage_map: dict[str, int | None] = {}
    parts: list[str] = []
    for label, path in (("/", "/"), ("/srv", "/srv")):
        try:
            du = shutil.disk_usage(path)
            pct = round((du.used / du.total) * 100) if du.total > 0 else 0
            usage_map[label] = pct
            parts.append(f"{label} {pct}%")
        except OSError:
            usage_map[label] = None
            parts.append(f"{label} N/A")
    return {
        "root_used_percent": usage_map["/"],
        "srv_used_percent": usage_map["/srv"],
        "summary": " | ".join(parts),
    }


def read_ups() -> dict[str, Any]:
    """Read AC adapter and battery state from sysfs."""
    ac = parse_uevent(AC_PATH)
    bat = parse_uevent(BAT_PATH)
    ac_online: bool | None = None
    if "POWER_SUPPLY_ONLINE" in ac:
        ac_online = ac["POWER_SUPPLY_ONLINE"] == "1"

    cap_raw = bat.get("POWER_SUPPLY_CAPACITY", "")
    battery_percent = int(cap_raw) if cap_raw.isdigit() else None
    battery_status = bat.get("POWER_SUPPLY_STATUS", "unknown")

    if battery_percent is None:
        summary = "brak danych"
    elif ac_online is True:
        summary = f"{battery_percent}% (AC)"
    elif ac_online is False:
        summary = f"{battery_percent}% (BATERIA)"
    else:
        summary = f"{battery_percent}% ({battery_status})"

    return {
        "ac_online": ac_online,
        "battery_percent": battery_percent,
        "battery_status": battery_status,
        "summary": summary,
    }


def read_uptime_human() -> str:
    """Format host uptime from /proc/uptime into a compact string."""
    if not UPTIME_PATH.is_file():
        return "brak danych"
    try:
        total_seconds = int(float(UPTIME_PATH.read_text(encoding="utf-8").split()[0]))
    except (OSError, ValueError, IndexError):
        return "brak danych"
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def format_backup_summary(backup_data: dict[str, Any]) -> str:
    """Format Restic backup status and time concisely."""
    result = str(backup_data.get("result") or "").strip().lower()
    if not result:
        return "brak danych"
    label = "OK" if result == "success" else result.upper()
    ts_raw = str(backup_data.get("last_exit_timestamp") or "").strip()
    match = re.search(r"\b(\d{2}:\d{2}):\d{2}\b", ts_raw)
    if match:
        return f"{label} ({match.group(1)})"
    return label


def read_health_mirror(mirror_path: Path | None) -> dict[str, Any]:
    """Read backup and Antigravity Hub status from mirrored healthcheck JSON."""
    if mirror_path is None or not mirror_path.is_file():
        return {"backup_summary": "brak danych", "hub_mode": "brak danych"}
    try:
        data = json.loads(mirror_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"backup_summary": "brak danych", "hub_mode": "brak danych"}
    if not isinstance(data, dict):
        return {"backup_summary": "brak danych", "hub_mode": "brak danych"}
    backup = data.get("backup") if isinstance(data.get("backup"), dict) else {}
    hub = data.get("antigravity_hub") if isinstance(data.get("antigravity_hub"), dict) else {}
    hub_mode = str(hub.get("mode") or "").strip() or "brak danych"
    return {
        "backup_summary": format_backup_summary(backup),
        "hub_mode": hub_mode,
    }


def format_compact_tokens(value: int | float) -> str:
    """Format token count concisely (e.g. 12.1M, 315k, 850)."""
    n = int(round(value))
    if abs(n) >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if abs(n) >= 1_000:
        return f"{n / 1_000:.0f}k" if abs(n) >= 10_000 else f"{n / 1_000:.1f}k"
    return str(n)


def format_tokens_updated(raw_ts: Any) -> tuple[str, int | None]:
    """Format token mirror generated_at timestamp in Warsaw time and compute age."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return "brak danych", None
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return "brak danych", None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    now_warsaw = dt.datetime.now(WARSAW_TZ)
    parsed_warsaw = parsed.astimezone(WARSAW_TZ)
    label = (
        parsed_warsaw.strftime("%H:%M")
        if parsed_warsaw.date() == now_warsaw.date()
        else parsed_warsaw.strftime("%Y-%m-%d %H:%M")
    )
    age_seconds = max(0, int(now_warsaw.timestamp() - parsed.timestamp()))
    return label, age_seconds


def _empty_tokens_payload() -> dict[str, Any]:
    """Return a safe fallback payload when the token mirror is missing or invalid."""
    return {
        "status": "no_data",
        "available": False,
        "schema_version": 1,
        "generated_at": None,
        "updated_human": "brak danych",
        "age_seconds": None,
        "transcripts_scanned": 0,
        "steps_5h": 0,
        "uncached_in_5h": 0,
        "cache_read_5h": 0,
        "output_5h": 0,
        "cache_hit_pct_5h": 0.0,
        "cache_hit_label_5h": "brak danych",
        "compact_5h": "brak danych",
        "summary_5h": "brak danych",
        "steps_24h": 0,
        "uncached_in_24h": 0,
        "cache_read_24h": 0,
        "output_24h": 0,
        "cache_hit_pct_24h": 0.0,
        "cache_hit_label_24h": "brak danych",
        "compact_24h": "brak danych",
        "summary_24h": "brak danych",
        "steps_7d": 0,
        "uncached_in_7d": 0,
        "cache_read_7d": 0,
        "output_7d": 0,
        "cache_hit_pct_7d": 0.0,
        "cache_hit_label_7d": "brak danych",
        "compact_7d": "brak danych",
        "summary_7d": "brak danych",
        "cold_handoffs_7d": 0,
        "compactions_7d": 0,
        "cold_cache_5m_7d": 0,
        "quota_available": False,
        "quota_fetched_at": None,
        "quota_gemini_5h_pct": None,
        "quota_gemini_7d_pct": None,
        "quota_3p_5h_pct": None,
        "quota_3p_7d_pct": None,
        "quota_summary": "brak danych",
        "quota_3p_summary": "brak danych",
        "quota": {
            "available": False,
            "fetched_at": None,
            "summary": "brak danych",
            "gemini_5h_pct": None,
            "gemini_7d_pct": None,
            "3p_5h_pct": None,
            "3p_7d_pct": None,
        },
        "summary": {},
    }


def _fraction_to_percent(raw_value: Any) -> int | None:
    """Convert a 0..1 remaining_fraction value into a clamped integer percent."""
    if not isinstance(raw_value, (int, float)) or isinstance(raw_value, bool):
        return None
    clamped = max(0.0, min(1.0, float(raw_value)))
    return int(round(clamped * 100))


def _format_window_summary(pct_5h: int | None, pct_7d: int | None) -> str:
    """Format 5h/7d remaining quota percentages concisely."""
    parts: list[str] = []
    if pct_5h is not None:
        parts.append(f"5h: {pct_5h}%")
    if pct_7d is not None:
        parts.append(f"7d: {pct_7d}%")
    return " | ".join(parts)


def extract_quota_details(raw_quota: dict[str, Any], raw_summary: dict[str, Any]) -> dict[str, Any]:
    """Extract sanitized quota percentages and compact labels from agy usage --json."""
    available = bool(raw_quota.get("available"))
    fetched_at = raw_quota.get("fetched_at") if isinstance(raw_quota.get("fetched_at"), str) else None
    fallback_summary = str(raw_quota.get("summary") or raw_summary.get("quota_summary") or "").strip() or "brak danych"

    gemini_5h_pct: int | None = None
    gemini_7d_pct: int | None = None
    third_party_5h_pct: int | None = None
    third_party_7d_pct: int | None = None

    raw = raw_quota.get("raw")
    command = raw.get("command") if isinstance(raw, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None

    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_name = str(group.get("name") or "").strip().lower()
            is_gemini_group = "gemini" in group_name
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                bucket_id = str(bucket.get("id") or "").strip().lower()
                window = str(bucket.get("window") or "").strip().lower()
                pct = _fraction_to_percent(bucket.get("remaining_fraction"))
                if pct is None:
                    continue
                if bucket_id == "gemini-5h" or (is_gemini_group and window == "5h"):
                    gemini_5h_pct = pct
                elif bucket_id == "gemini-weekly" or (is_gemini_group and window == "weekly"):
                    gemini_7d_pct = pct
                elif bucket_id == "3p-5h" or (not is_gemini_group and window == "5h"):
                    third_party_5h_pct = pct
                elif bucket_id == "3p-weekly" or (not is_gemini_group and window == "weekly"):
                    third_party_7d_pct = pct

    gemini_summary = _format_window_summary(gemini_5h_pct, gemini_7d_pct)
    third_party_summary = _format_window_summary(third_party_5h_pct, third_party_7d_pct) or "brak danych"

    if gemini_summary:
        summary = gemini_summary
    elif third_party_summary != "brak danych":
        summary = third_party_summary
    else:
        summary = fallback_summary

    return {
        "available": available,
        "fetched_at": fetched_at,
        "gemini_5h_pct": gemini_5h_pct,
        "gemini_7d_pct": gemini_7d_pct,
        "3p_5h_pct": third_party_5h_pct,
        "3p_7d_pct": third_party_7d_pct,
        "summary": summary,
        "3p_summary": third_party_summary,
    }


def collect_tokens_payload(tokens_mirror_path: Path | None) -> dict[str, Any]:
    """Read sanitized Antigravity token summary and quota from mirrored JSON."""
    if tokens_mirror_path is None or not tokens_mirror_path.is_file():
        return _empty_tokens_payload()
    try:
        data = json.loads(tokens_mirror_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_tokens_payload()
    if not isinstance(data, dict):
        return _empty_tokens_payload()

    raw_summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    raw_quota = data.get("quota") if isinstance(data.get("quota"), dict) else {}

    generated_at = data.get("generated_at") if isinstance(data.get("generated_at"), str) else None
    updated_human, age_seconds = format_tokens_updated(generated_at)

    def _int_field(source: dict[str, Any], key: str) -> int:
        val = source.get(key)
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0

    def _float_field(source: dict[str, Any], key: str) -> float:
        val = source.get(key)
        return round(float(val), 1) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0.0

    payload: dict[str, Any] = {
        "status": "ok",
        "available": True,
        "schema_version": _int_field(data, "schema_version") or 1,
        "generated_at": generated_at,
        "updated_human": updated_human,
        "age_seconds": age_seconds,
        "transcripts_scanned": _int_field(data, "transcripts_scanned"),
    }

    sanitized_summary: dict[str, Any] = {}
    for win in ("5h", "24h", "7d"):
        steps = _int_field(raw_summary, f"steps_{win}")
        uncached_in = _int_field(raw_summary, f"uncached_in_{win}")
        cache_read = _int_field(raw_summary, f"cache_read_{win}")
        output = _int_field(raw_summary, f"output_{win}")
        cache_hit_pct = _float_field(raw_summary, f"cache_hit_pct_{win}")
        cache_hit_label = f"{cache_hit_pct:.1f}%"
        compact = f"{format_compact_tokens(uncached_in)} / {format_compact_tokens(output)}"
        win_summary = str(raw_summary.get(f"summary_{win}") or "").strip() or (
            f"in {format_compact_tokens(uncached_in)} | "
            f"out {format_compact_tokens(output)} | "
            f"cache {cache_hit_pct:.1f}%"
        )

        payload[f"steps_{win}"] = steps
        payload[f"uncached_in_{win}"] = uncached_in
        payload[f"cache_read_{win}"] = cache_read
        payload[f"output_{win}"] = output
        payload[f"cache_hit_pct_{win}"] = cache_hit_pct
        payload[f"cache_hit_label_{win}"] = cache_hit_label
        payload[f"compact_{win}"] = compact
        payload[f"summary_{win}"] = win_summary

        sanitized_summary[f"steps_{win}"] = steps
        sanitized_summary[f"uncached_in_{win}"] = uncached_in
        sanitized_summary[f"cache_read_{win}"] = cache_read
        sanitized_summary[f"output_{win}"] = output
        sanitized_summary[f"cache_hit_pct_{win}"] = cache_hit_pct
        sanitized_summary[f"summary_{win}"] = win_summary

    cold_handoffs_7d = _int_field(raw_summary, "cold_handoffs_7d")
    compactions_7d = _int_field(raw_summary, "compactions_7d")
    cold_cache_5m_7d = _int_field(raw_summary, "cold_cache_5m_7d")
    payload["cold_handoffs_7d"] = cold_handoffs_7d
    payload["compactions_7d"] = compactions_7d
    payload["cold_cache_5m_7d"] = cold_cache_5m_7d
    sanitized_summary["cold_handoffs_7d"] = cold_handoffs_7d
    sanitized_summary["compactions_7d"] = compactions_7d
    sanitized_summary["cold_cache_5m_7d"] = cold_cache_5m_7d

    quota_details = extract_quota_details(raw_quota, raw_summary)

    payload["quota_available"] = quota_details["available"]
    payload["quota_fetched_at"] = quota_details["fetched_at"]
    payload["quota_gemini_5h_pct"] = quota_details["gemini_5h_pct"]
    payload["quota_gemini_7d_pct"] = quota_details["gemini_7d_pct"]
    payload["quota_3p_5h_pct"] = quota_details["3p_5h_pct"]
    payload["quota_3p_7d_pct"] = quota_details["3p_7d_pct"]
    payload["quota_summary"] = quota_details["summary"]
    payload["quota_3p_summary"] = quota_details["3p_summary"]
    sanitized_summary["quota_summary"] = quota_details["summary"]

    payload["quota"] = {
        "available": quota_details["available"],
        "fetched_at": quota_details["fetched_at"],
        "summary": quota_details["summary"],
        "gemini_5h_pct": quota_details["gemini_5h_pct"],
        "gemini_7d_pct": quota_details["gemini_7d_pct"],
        "3p_5h_pct": quota_details["3p_5h_pct"],
        "3p_7d_pct": quota_details["3p_7d_pct"],
    }
    payload["summary"] = sanitized_summary
    return payload


def collect_host_status(mirror_path: Path | None) -> dict[str, Any]:
    """Collect live g580 host metrics plus mirrored healthcheck summaries."""
    mem = read_meminfo()
    disks = read_disks()
    ups = read_ups()
    mirror = read_health_mirror(mirror_path)
    return {
        "status": "ok",
        "ram_total_gib": mem["total_gib"],
        "ram_available_gib": mem["available_gib"],
        "ram_summary": mem["summary"],
        "disk_root_used_percent": disks["root_used_percent"],
        "disk_srv_used_percent": disks["srv_used_percent"],
        "disk_summary": disks["summary"],
        "ups_ac_online": ups["ac_online"],
        "ups_battery_percent": ups["battery_percent"],
        "ups_battery_status": ups["battery_status"],
        "ups_summary": ups["summary"],
        "backup_summary": mirror["backup_summary"],
        "hub_mode": mirror["hub_mode"],
        "uptime_human": read_uptime_human(),
    }


def format_last_seen(raw_ts: Any, online: bool) -> str:
    """Format Tailscale LastSeen RFC 3339 timestamp for display."""
    if online:
        return "teraz"
    if not isinstance(raw_ts, str) or not raw_ts or raw_ts.startswith("0001-01-01"):
        return "nieznany"
    normalized = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return raw_ts
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(WARSAW_TZ).strftime("%Y-%m-%d %H:%M")


def match_device_status(devices: list[dict[str, Any]], candidates: tuple[str, ...]) -> str:
    """Find device status label by case-insensitive normalized hostname match."""
    for dev in devices:
        raw_name = str(dev.get("hostname") or "").strip().lower()
        normalized = raw_name.replace(" ", "-")
        for needle in candidates:
            if raw_name == needle or normalized == needle or needle in normalized:
                return "ONLINE" if dev.get("online") else "OFFLINE"
    return "N/A"


def query_tailscale_status() -> dict[str, Any]:
    """Run 'tailscale status --json' locally and return parsed JSON."""
    proc = subprocess.run(
        ["tailscale", "status", "--json"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit={proc.returncode}"
        raise RuntimeError(f"tailscale status failed: {detail}")
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise ValueError("tailscale status returned non-object JSON")
    return data


def collect_devices_payload() -> dict[str, Any]:
    """Parse Tailscale Self and Peer entries into device list and summary fields."""
    raw = query_tailscale_status()
    nodes: list[dict[str, Any]] = []

    self_node = raw.get("Self")
    if isinstance(self_node, dict) and self_node.get("HostName"):
        nodes.append(self_node)

    peers = raw.get("Peer")
    if isinstance(peers, dict):
        for peer in peers.values():
            if isinstance(peer, dict) and peer.get("HostName"):
                nodes.append(peer)

    devices: list[dict[str, Any]] = []
    for node in nodes:
        online = bool(node.get("Online"))
        devices.append(
            {
                "hostname": str(node.get("HostName")),
                "os": str(node.get("OS") or "unknown"),
                "online": online,
                "last_seen": format_last_seen(node.get("LastSeen"), online),
            }
        )

    devices.sort(key=lambda item: (not item["online"], item["hostname"].lower()))
    online_count = sum(1 for item in devices if item["online"])
    total_count = len(devices)

    return {
        "online_count": online_count,
        "total_count": total_count,
        "online_summary": f"{online_count}/{total_count} online",
        "arch_pc_status": match_device_status(devices, ("xkonzi-pc",)),
        "g580_status": match_device_status(devices, ("g580",)),
        "cudy_status": match_device_status(devices, ("cudy-tr3000",)),
        "s22_status": match_device_status(devices, ("s22",)),
        "tab_s10_status": match_device_status(devices, ("tab-s10", "s10-lite", "s10")),
        "devices": devices,
    }


def collect_arch_pc_status(target_host: str) -> dict[str, Any]:
    """Extract online status and last_seen for Arch PC from Tailscale."""
    devices_payload = collect_devices_payload()
    target_norm = target_host.strip().lower()
    for dev in devices_payload["devices"]:
        if dev["hostname"].strip().lower() == target_norm:
            online = bool(dev["online"])
            return {
                "hostname": dev["hostname"],
                "online": online,
                "status_label": "ONLINE" if online else "OFFLINE",
                "last_seen": dev["last_seen"],
            }
    return {
        "hostname": target_host,
        "online": False,
        "status_label": "OFFLINE",
        "last_seen": "nieznany",
    }


def build_magic_packet(mac_address: str) -> bytes:
    """Validate MAC address and construct a 102-byte Wake-on-LAN Magic Packet."""
    cleaned = mac_address.strip()
    if not MAC_RE.match(cleaned):
        raise ValueError("Invalid MAC address format")
    mac_hex = cleaned.replace(":", "").replace("-", "")
    return b"\xff" * 6 + bytes.fromhex(mac_hex) * 16


def send_magic_packet(mac_address: str, broadcast_ip: str, wol_port: int) -> None:
    """Send 3 Wake-on-LAN Magic Packets via UDP broadcast."""
    packet = build_magic_packet(mac_address)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for idx in range(3):
            sock.sendto(packet, (broadcast_ip, wol_port))
            if idx < 2:
                time.sleep(0.2)


def publish_ntfy(
    base_url: str,
    topic: str,
    token: str,
    title: str,
    message: str,
    tags: str,
    priority: str = "default",
) -> None:
    """Publish a notification to self-hosted ntfy (best-effort)."""
    if not base_url or not topic or not token:
        return
    endpoint = f"{base_url.rstrip('/')}/{topic}"
    req = urllib.request.Request(
        endpoint,
        data=message.encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Title": title,
            "Tags": tags,
            "Priority": priority,
            "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": "homelab-api/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10):
            return
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"[WARN] ntfy notification failed: {exc}", file=sys.stderr)


class ApiState:
    """Runtime configuration and single-flight WoL watcher state."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self._watch_lock = threading.Lock()
        self._watch_active = False

    def is_arch_pc_online(self) -> bool:
        try:
            status = collect_arch_pc_status(self.config["arch_pc_tailscale_host"])
            return bool(status.get("online"))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            return False

    def wait_until_online(self, timeout_seconds: float, poll_interval: float) -> tuple[bool, int]:
        """Poll Tailscale until Arch PC reports online or timeout expires."""
        started = time.monotonic()
        deadline = started + max(0.0, timeout_seconds)
        while True:
            if self.is_arch_pc_online():
                return True, max(1, round(time.monotonic() - started))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, max(1, round(time.monotonic() - started))
            time.sleep(min(poll_interval, remaining))

    def start_background_watch(self) -> bool:
        """Start a single-flight background watcher that notifies via ntfy."""
        with self._watch_lock:
            if self._watch_active:
                return False
            self._watch_active = True

        def _worker() -> None:
            try:
                online, elapsed = self.wait_until_online(
                    self.config["wol_watch_timeout"],
                    self.config["wol_poll_interval"],
                )
                if online:
                    publish_ntfy(
                        self.config["ntfy_base_url"],
                        self.config["ntfy_topic"],
                        self.config["ntfy_token"],
                        title="Arch PC online",
                        message=f"Arch PC zameldował się w Tailscale ({elapsed} s).",
                        tags="white_check_mark,desktop_computer",
                        priority="default",
                    )
                else:
                    publish_ntfy(
                        self.config["ntfy_base_url"],
                        self.config["ntfy_topic"],
                        self.config["ntfy_token"],
                        title="Arch PC offline",
                        message=f"Arch PC nadal nie odpowiada w Tailscale po {int(self.config['wol_watch_timeout'])} s.",
                        tags="warning,desktop_computer",
                        priority="default",
                    )
            finally:
                with self._watch_lock:
                    self._watch_active = False

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return True


def format_text_response(path: str, payload: dict[str, Any]) -> str:
    """Format an endpoint payload as concise Polish plain text for shortcut tiles."""
    if path == "/v1/health":
        return "homelab-api OK"
    if path == "/v1/host/status":
        return (
            f"g580 | RAM: {payload['ram_summary']} | "
            f"Dyski: {payload['disk_summary']} | "
            f"UPS: {payload['ups_summary']} | "
            f"Backup: {payload['backup_summary']} | "
            f"Hub: {payload['hub_mode']}"
        )
    if path == "/v1/tokens":
        if not payload.get("available"):
            return "Antigravity Tokeny: brak danych"
        return (
            f"Antigravity ({payload.get('updated_human', 'brak danych')}) | "
            f"5h: {payload.get('summary_5h', 'brak danych')} | "
            f"24h: {payload.get('summary_24h', 'brak danych')} | "
            f"7d: {payload.get('summary_7d', 'brak danych')} | "
            f"Quota: {payload.get('quota_summary', 'brak danych')}"
        )
    if path == "/v1/devices":
        lines = [f"Tailscale: {payload['online_summary']}"]
        for dev in payload.get("devices", []):
            state = "ONLINE" if dev.get("online") else f"OFFLINE ({dev.get('last_seen')})"
            lines.append(f"- {dev.get('hostname')}: {state}")
        return "\n".join(lines)
    if path == "/v1/arch-pc/status":
        if payload.get("online"):
            return f"Arch PC: ONLINE ({payload.get('hostname')})"
        return f"Arch PC: OFFLINE (ostatnio: {payload.get('last_seen')})"
    if path == "/v1/arch-pc/wake":
        return str(payload.get("message") or payload.get("status") or "OK")
    return json.dumps(payload, ensure_ascii=False)


class ThreadingUnixStreamServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Multi-threaded Unix domain socket HTTP server."""

    daemon_threads = True
    allow_reuse_address = True


def make_handler(api_state: ApiState) -> type[http.server.BaseHTTPRequestHandler]:
    """Bind ApiState into an HTTP request handler class."""

    class HomelabApiHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self) -> str:
            return "unix"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_response(self, status_code: int, payload: dict[str, Any], as_text: bool, route_path: str) -> None:
            if as_text:
                body = (format_text_response(route_path, payload) + "\n").encode("utf-8")
                content_type = "text/plain; charset=utf-8"
            else:
                body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
                content_type = "application/json; charset=utf-8"
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _is_authorized(self) -> bool:
            expected = api_state.config["api_token"]
            auth_header = self.headers.get("Authorization", "")
            if not auth_header.startswith("Bearer "):
                return False
            provided = auth_header[len("Bearer ") :].strip()
            return bool(expected) and hmac.compare_digest(provided, expected)

        def _handle_request(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            as_text = query.get("format", [""])[-1].strip().lower() == "text"

            known_routes = {
                "/v1/health": "GET",
                "/v1/host/status": "GET",
                "/v1/tokens": "GET",
                "/v1/devices": "GET",
                "/v1/arch-pc/status": "GET",
                "/v1/arch-pc/wake": "POST",
            }
            if route not in known_routes:
                self._send_response(404, {"error": "not_found"}, as_text=False, route_path=route)
                return
            if known_routes[route] != method:
                self._send_response(405, {"error": "method_not_allowed"}, as_text=False, route_path=route)
                return

            if route == "/v1/health":
                self._send_response(200, {"status": "ok"}, as_text=as_text, route_path=route)
                return

            if not self._is_authorized():
                self._send_response(401, {"error": "unauthorized"}, as_text=False, route_path=route)
                return

            try:
                if route == "/v1/host/status":
                    payload = collect_host_status(api_state.config["health_mirror_path"])
                    self._send_response(200, payload, as_text=as_text, route_path=route)
                    return

                if route == "/v1/tokens":
                    payload = collect_tokens_payload(api_state.config.get("tokens_mirror_path"))
                    self._send_response(200, payload, as_text=as_text, route_path=route)
                    return

                if route == "/v1/devices":
                    payload = collect_devices_payload()
                    self._send_response(200, payload, as_text=as_text, route_path=route)
                    return

                if route == "/v1/arch-pc/status":
                    payload = collect_arch_pc_status(api_state.config["arch_pc_tailscale_host"])
                    self._send_response(200, payload, as_text=as_text, route_path=route)
                    return

                if route == "/v1/arch-pc/wake":
                    wait = parse_bool_param(query.get("wait", []), default=False)
                    notify = parse_bool_param(query.get("notify", []), default=(not wait))
                    send_magic_packet(
                        api_state.config["arch_pc_mac"],
                        api_state.config["arch_pc_broadcast_ip"],
                        api_state.config["arch_pc_wol_port"],
                    )
                    if wait:
                        online, elapsed = api_state.wait_until_online(
                            api_state.config["wol_wait_timeout"],
                            api_state.config["wol_poll_interval"],
                        )
                        message = (
                            f"Arch PC online ({elapsed} s)"
                            if online
                            else "Wysłano WoL — Arch PC nadal wstaje"
                        )
                        payload = {
                            "status": "ok",
                            "online": online,
                            "elapsed_seconds": elapsed,
                            "message": message,
                        }
                        self._send_response(200, payload, as_text=as_text, route_path=route)
                        return

                    watching = False
                    if notify:
                        watching = api_state.start_background_watch()
                    payload = {
                        "status": "accepted",
                        "online": False,
                        "watching_online": watching,
                        "message": "Wysłano WoL do Arch PC",
                    }
                    self._send_response(202, payload, as_text=as_text, route_path=route)
                    return
            except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                self._send_response(500, {"error": "internal_error", "detail": str(exc)}, as_text=False, route_path=route)

        def do_GET(self) -> None:  # noqa: N802
            self._handle_request("GET")

        def do_POST(self) -> None:  # noqa: N802
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            if content_len > 0:
                self.rfile.read(min(content_len, 65536))
            self._handle_request("POST")

    return HomelabApiHandler


def load_config_from_env() -> dict[str, Any]:
    """Load and validate homelab-api runtime configuration from environment."""
    api_token = os.environ.get("HOMELAB_API_TOKEN", "").strip()
    arch_pc_mac = os.environ.get("ARCH_PC_MAC", "").strip()
    if not api_token:
        raise ValueError("HOMELAB_API_TOKEN must be set")
    if not MAC_RE.match(arch_pc_mac):
        raise ValueError("ARCH_PC_MAC must be a valid MAC address")

    mirror_raw = os.environ.get("HEALTH_MIRROR_PATH", "").strip()
    tokens_mirror_raw = os.environ.get("TOKENS_MIRROR_PATH", "/var/lib/homelab-health/tokens.json").strip()
    return {
        "socket_path": Path(os.environ.get("HOMELAB_API_SOCKET_PATH", "/run/homelab-api/api.sock")),
        "api_token": api_token,
        "arch_pc_mac": arch_pc_mac,
        "arch_pc_broadcast_ip": os.environ.get("ARCH_PC_BROADCAST_IP", "192.168.10.255").strip(),
        "arch_pc_wol_port": int(os.environ.get("ARCH_PC_WOL_PORT", "9")),
        "arch_pc_tailscale_host": os.environ.get("ARCH_PC_TAILSCALE_HOST", "xkonzi-pc").strip(),
        "health_mirror_path": Path(mirror_raw) if mirror_raw else None,
        "tokens_mirror_path": Path(tokens_mirror_raw) if tokens_mirror_raw else None,
        "ntfy_base_url": os.environ.get("NTFY_BASE_URL", "").strip(),
        "ntfy_topic": os.environ.get("NTFY_TOPIC", "jobs").strip(),
        "ntfy_token": os.environ.get("NTFY_TOKEN", "").strip(),
        "wol_watch_timeout": float(os.environ.get("WOL_WATCH_TIMEOUT_SECONDS", "45")),
        "wol_wait_timeout": float(os.environ.get("WOL_WAIT_TIMEOUT_SECONDS", "35")),
        "wol_poll_interval": float(os.environ.get("WOL_POLL_INTERVAL_SECONDS", "2")),
    }


def serve_forever(config: dict[str, Any]) -> None:
    """Bind Unix socket and serve requests until interrupted."""
    socket_path: Path = config["socket_path"]
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists() or socket_path.is_symlink():
        socket_path.unlink()

    api_state = ApiState(config)
    server = ThreadingUnixStreamServer(str(socket_path), make_handler(api_state))
    os.chmod(socket_path, 0o666)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if socket_path.exists():
            socket_path.unlink()


def main() -> int:
    """CLI entrypoint."""
    try:
        config = load_config_from_env()
    except ValueError as exc:
        print(f"[ERROR] Configuration error: {exc}", file=sys.stderr)
        return 1
    try:
        serve_forever(config)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
