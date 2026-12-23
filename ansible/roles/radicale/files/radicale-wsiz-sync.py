#!/usr/bin/env python3
# Managed by Ansible (homelab-infra, role: radicale)
"""Sync WSIiZ Outlook published ICS feed into an isolated Radicale CalDAV calendar.

Fetches a secret read-only ICS feed published from Outlook Web, normalizes
Windows TZIDs (e.g. 'Central European Standard Time') via zoneinfo, reformats
WSIiZ course codes/titles and Webex links for mobile readability, adds a
non-alarm display notification (-PT15M) strictly for online classes, and
reconciles events into Radicale CalDAV. Only events carrying both the configured
UID prefix and ``X-KONZI-MANAGED:wsiz-ics-sync`` are ever updated or deleted.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ENV_PATH = Path("/etc/radicale-wsiz-sync/env")
DEFAULT_UID_PREFIX = "konzi-wsiz-sync-"
DEFAULT_ONLINE_REMINDER = "-PT15M"
DEFAULT_TZ = "Europe/Warsaw"
DEFAULT_NOTIFY_BIN = "/usr/local/bin/homelab-notify"
DEFAULT_NOTIFY_TOPIC = "alerts"
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)

DAV_NS = "DAV:"
CALDAV_NS = "urn:ietf:params:xml:ns:caldav"

CALENDAR_QUERY_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
    "  <D:prop>"
    "    <D:getetag/>"
    "    <C:calendar-data/>"
    "  </D:prop>"
    "  <C:filter>"
    '    <C:comp-filter name="VCALENDAR">'
    '      <C:comp-filter name="VEVENT"/>'
    "    </C:comp-filter>"
    "  </C:filter>"
    "</C:calendar-query>"
)

WINDOWS_TO_IANA_TZ: dict[str, str] = {
    "Central European Standard Time": "Europe/Warsaw",
    "W. Europe Standard Time": "Europe/Berlin",
    "Romance Standard Time": "Europe/Paris",
    "UTC": "UTC",
    "Coordinated Universal Time": "UTC",
    "GMT Standard Time": "UTC",
}

VTIMEZONE_EUROPE_WARSAW = [
    "BEGIN:VTIMEZONE",
    "TZID:Europe/Warsaw",
    "X-LIC-LOCATION:Europe/Warsaw",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]

_UNESCAPE_RE = re.compile(r"\\([\\,;nN])")
_DURATION_RE = re.compile(r"^[+-]?P(?:(\d+)W|(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$")
_WSIZ_SUMMARY_RE = re.compile(
    r"^(?P<code>[A-Z0-9]+(?:\.[A-Z0-9]+)+)\s+"
    r"(?P<variant>[A-Z0-9]{1,4})\s+"
    r"(?P<group>[A-ZĄĆĘŁŃÓŚŹŻ]{1,4}\d+[A-Za-z0-9-]*)\s+"
    r"(?P<year>20\d{2})\s+"
    r"(?P<sem>[LZ])\s+"
    r"(?P<subject>.+)$"
)
_GROUP_TYPE_RE = re.compile(r"^([A-ZĄĆĘŁŃÓŚŹŻ]+)")


class SyncError(Exception):
    """Raised on fatal HTTP, XML, ICS, or configuration errors (fail-closed)."""


class EmptySourceGuardError(SyncError):
    """Raised when the source ICS feed contains zero events unexpectedly."""


@dataclasses.dataclass(frozen=True)
class SyncConfig:
    """Runtime configuration for Outlook ICS -> Radicale CalDAV sync."""

    base_url: str
    username: str
    password: str
    ics_url: str
    target_collection: str
    uid_prefix: str
    online_reminder: str | None
    default_tz: str
    notify_bin: str
    notify_topic: str
    timeout: float = 20.0
    retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS


@dataclasses.dataclass(frozen=True)
class ParsedTimeValue:
    """Normalized DTSTART or DTEND representation."""

    is_date: bool
    date_val: datetime.date | None
    dt_val: datetime.datetime | None
    tz_name: str | None


@dataclasses.dataclass(frozen=True)
class RawVEvent:
    """Raw VEVENT extracted from the Outlook ICS feed."""

    uid: str
    recurrence_id: str
    summary: str
    location: str
    description: str
    dtstart_raw: tuple[dict[str, str], str] | None
    dtend_raw: tuple[dict[str, str], str] | None
    status: str
    rrule: str
    transp: str


@dataclasses.dataclass(frozen=True)
class NormalizedEvent:
    """Formatted event ready to render into RFC 5545 VCALENDAR."""

    uid: str
    source_uid: str
    summary: str
    location: str
    description: str
    url: str | None
    is_online: bool
    is_all_day: bool
    is_recurring: bool
    start_date: datetime.date | None
    end_date: datetime.date | None
    start_dt: datetime.datetime | None
    end_dt: datetime.datetime | None
    tzid: str | None
    rrule: str
    transp: str
    reminder: str | None


@dataclasses.dataclass(frozen=True)
class RemoteResource:
    """Raw resource returned from a CalDAV REPORT query."""

    href: str
    etag: str
    body: str


@dataclasses.dataclass(frozen=True)
class ExistingEvent:
    """Parsed CalDAV VEVENT summary with strict ownership status."""

    href: str
    etag: str
    ics_text: str
    uid: str
    is_managed: bool


@dataclasses.dataclass
class SyncStats:
    """Aggregate execution counters."""

    events_fetched: int = 0
    events_cancelled_skipped: int = 0
    events_formatted_wsiz: int = 0
    events_fallback_plain: int = 0
    events_online: int = 0
    events_onsite: int = 0
    events_desired: int = 0
    existing_total: int = 0
    existing_managed: int = 0
    preserved_manual: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    warnings: list[str] = dataclasses.field(default_factory=list)
    dry_run: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "dry_run": self.dry_run,
            "events_fetched": self.events_fetched,
            "events_cancelled_skipped": self.events_cancelled_skipped,
            "events_formatted_wsiz": self.events_formatted_wsiz,
            "events_fallback_plain": self.events_fallback_plain,
            "events_online": self.events_online,
            "events_onsite": self.events_onsite,
            "events_desired": self.events_desired,
            "existing_total": self.existing_total,
            "existing_managed": self.existing_managed,
            "preserved_manual": self.preserved_manual,
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "deleted": self.deleted,
            "warnings_count": len(self.warnings),
            "warnings": self.warnings,
        }


def redact_secret(text: str, secret: str) -> str:
    """Mask the secret ICS feed URL if it ever appears in error text."""
    if not secret:
        return text
    return text.replace(secret, "<WSIZ_ICS_URL>")


def load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from an environment file without shell expansion."""
    if not path.is_file():
        raise FileNotFoundError(f"Sync env file not found: {path}")

    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        values[key] = val
    return values


def validate_duration(raw_value: str) -> str | None:
    """Validate an optional RFC 5545 reminder duration."""
    val = raw_value.strip()
    if not val:
        return None
    if val in ("P", "+P", "-P", "PT", "+PT", "-PT") or not _DURATION_RE.match(val):
        raise SyncError(f"Invalid RFC 5545 reminder trigger duration: {val!r}")
    return val


def load_config(env_file: Path | None, timeout: float = 20.0) -> SyncConfig:
    """Load configuration from env file plus environment overrides."""
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_env_file(env_file))
    elif DEFAULT_ENV_PATH.is_file():
        merged.update(load_env_file(DEFAULT_ENV_PATH))

    for key in (
        "RADICALE_BASE_URL",
        "RADICALE_SYNC_USER",
        "RADICALE_SYNC_PASSWORD",
        "RADICALE_WSIZ_ICS_URL",
        "RADICALE_WSIZ_TARGET_COLLECTION",
        "RADICALE_WSIZ_UID_PREFIX",
        "RADICALE_WSIZ_ONLINE_REMINDER",
        "RADICALE_WSIZ_DEFAULT_TZ",
        "RADICALE_SYNC_NOTIFY_BIN",
        "RADICALE_SYNC_NOTIFY_TOPIC",
    ):
        if key in os.environ:
            merged[key] = os.environ[key].strip()

    required = (
        "RADICALE_BASE_URL",
        "RADICALE_SYNC_USER",
        "RADICALE_SYNC_PASSWORD",
        "RADICALE_WSIZ_ICS_URL",
        "RADICALE_WSIZ_TARGET_COLLECTION",
    )
    missing = [key for key in required if not merged.get(key, "").strip()]
    if missing:
        raise SyncError(f"Missing required configuration keys: {', '.join(missing)}")

    ics_url = merged["RADICALE_WSIZ_ICS_URL"].strip()
    parsed_ics = urllib.parse.urlsplit(ics_url)
    if parsed_ics.scheme not in ("http", "https") or not parsed_ics.netloc:
        raise SyncError("RADICALE_WSIZ_ICS_URL must be a valid HTTP/HTTPS URL.")

    uid_prefix = merged.get("RADICALE_WSIZ_UID_PREFIX", DEFAULT_UID_PREFIX).strip()
    if not uid_prefix:
        raise SyncError("RADICALE_WSIZ_UID_PREFIX must not be empty.")

    raw_reminder = merged["RADICALE_WSIZ_ONLINE_REMINDER"] if "RADICALE_WSIZ_ONLINE_REMINDER" in merged else DEFAULT_ONLINE_REMINDER
    online_reminder = validate_duration(raw_reminder)

    default_tz = merged.get("RADICALE_WSIZ_DEFAULT_TZ", DEFAULT_TZ).strip() or DEFAULT_TZ
    try:
        ZoneInfo(default_tz)
    except ZoneInfoNotFoundError as exc:
        raise SyncError(f"Unknown RADICALE_WSIZ_DEFAULT_TZ: {default_tz!r}") from exc

    return SyncConfig(
        base_url=merged["RADICALE_BASE_URL"].strip().rstrip("/"),
        username=merged["RADICALE_SYNC_USER"].strip(),
        password=merged["RADICALE_SYNC_PASSWORD"],
        ics_url=ics_url,
        target_collection=merged["RADICALE_WSIZ_TARGET_COLLECTION"].strip("/"),
        uid_prefix=uid_prefix,
        online_reminder=online_reminder,
        default_tz=default_tz,
        notify_bin=merged.get("RADICALE_SYNC_NOTIFY_BIN", DEFAULT_NOTIFY_BIN).strip(),
        notify_topic=merged.get("RADICALE_SYNC_NOTIFY_TOPIC", DEFAULT_NOTIFY_TOPIC).strip(),
        timeout=timeout,
    )


def unfold_lines(text: str) -> list[str]:
    """Unfold RFC 5545 folded lines (CRLF or LF + space/tab)."""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return [line for line in unfolded if line != ""]


def split_content_line(line: str) -> tuple[str, dict[str, str], str] | None:
    """Parse ``NAME[;PARAM=VAL...]:VALUE`` respecting double-quoted parameters."""
    in_quotes = False
    colon_idx = -1
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon_idx = idx
            break
    if colon_idx <= 0:
        return None

    head = line[:colon_idx]
    value = line[colon_idx + 1 :]

    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in head:
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == ";" and not in_quotes:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))

    prop_name = parts[0].strip().upper()
    params: dict[str, str] = {}
    for raw_param in parts[1:]:
        if "=" in raw_param:
            p_key, p_val = raw_param.split("=", 1)
            params[p_key.strip().upper()] = p_val.strip().strip('"')
        elif raw_param.strip():
            params[raw_param.strip().upper()] = ""

    return prop_name, params, value


def unescape_text(value: str) -> str:
    """Unescape RFC 5545 backslash sequences."""
    def _repl(match: re.Match[str]) -> str:
        token = match.group(1)
        if token in ("n", "N"):
            return "\n"
        return token

    return _UNESCAPE_RE.sub(_repl, value)


def escape_ics_text(value: str) -> str:
    """Escape text value per RFC 5545 Section 3.3.11."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )


def fold_ics_line(line: str, limit: int = 75) -> list[str]:
    """Fold an iCalendar line to at most ``limit`` UTF-8 octets per physical line."""
    encoded = line.encode("utf-8")
    if len(encoded) <= limit:
        return [line]

    chunks: list[str] = []
    current_chars: list[str] = []
    current_bytes = 0

    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        if current_bytes + ch_len > limit and current_chars:
            chunks.append("".join(current_chars))
            current_chars = [" ", ch]
            current_bytes = 1 + ch_len
        else:
            current_chars.append(ch)
            current_bytes += ch_len

    if current_chars:
        chunks.append("".join(current_chars))
    return chunks


def resolve_tzid(raw_tzid: str | None, default_tz: str, warnings: list[str]) -> str:
    """Map Microsoft Windows TZIDs or validate IANA TZIDs via zoneinfo."""
    if not raw_tzid:
        return default_tz
    cleaned = raw_tzid.strip()
    if cleaned in WINDOWS_TO_IANA_TZ:
        return WINDOWS_TO_IANA_TZ[cleaned]
    try:
        ZoneInfo(cleaned)
        return cleaned
    except ZoneInfoNotFoundError:
        warnings.append(f"Unknown TZID {cleaned!r}; falling back to {default_tz}.")
        return default_tz


def parse_ics_time(
    raw_value: str,
    params: dict[str, str],
    default_tz: str,
    warnings: list[str],
) -> ParsedTimeValue:
    """Parse RFC 5545 DATE or DATE-TIME into an aware datetime or date."""
    val = raw_value.strip()
    is_date = params.get("VALUE", "").upper() == "DATE" or (len(val) == 8 and val.isdigit())
    if is_date:
        date_val = datetime.datetime.strptime(val[:8], "%Y%m%d").date()
        return ParsedTimeValue(is_date=True, date_val=date_val, dt_val=None, tz_name=None)

    if val.endswith("Z"):
        dt_naive = datetime.datetime.strptime(val, "%Y%m%dT%H%M%SZ")
        dt_aware = dt_naive.replace(tzinfo=datetime.timezone.utc)
        return ParsedTimeValue(is_date=False, date_val=None, dt_val=dt_aware, tz_name="UTC")

    dt_naive = datetime.datetime.strptime(val, "%Y%m%dT%H%M%S")
    iana_tz = resolve_tzid(params.get("TZID"), default_tz, warnings)
    dt_aware = dt_naive.replace(tzinfo=ZoneInfo(iana_tz))
    return ParsedTimeValue(is_date=False, date_val=None, dt_val=dt_aware, tz_name=iana_tz)


def parse_outlook_ics(ics_text: str) -> list[RawVEvent]:
    """Extract raw VEVENT blocks from an Outlook ICS feed."""
    lines = unfold_lines(ics_text)
    has_vcalendar = any(line.upper() == "BEGIN:VCALENDAR" for line in lines)
    if not has_vcalendar:
        raise SyncError("Source ICS feed does not contain BEGIN:VCALENDAR.")

    events: list[RawVEvent] = []
    stack: list[str] = []
    cur: dict[str, object] | None = None

    for line in lines:
        parsed = split_content_line(line)
        if not parsed:
            continue
        prop, params, val = parsed
        val_upper = val.strip().upper()

        if prop == "BEGIN":
            stack.append(val_upper)
            if stack == ["VCALENDAR", "VEVENT"]:
                cur = {
                    "uid": "",
                    "recurrence_id": "",
                    "summary": "",
                    "location": "",
                    "description": "",
                    "dtstart_raw": None,
                    "dtend_raw": None,
                    "status": "",
                    "rrule": "",
                    "transp": "",
                }
            continue

        if prop == "END":
            if stack == ["VCALENDAR", "VEVENT"] and cur is not None:
                events.append(
                    RawVEvent(
                        uid=str(cur["uid"]),
                        recurrence_id=str(cur["recurrence_id"]),
                        summary=str(cur["summary"]),
                        location=str(cur["location"]),
                        description=str(cur["description"]),
                        dtstart_raw=cur["dtstart_raw"],  # type: ignore[arg-type]
                        dtend_raw=cur["dtend_raw"],  # type: ignore[arg-type]
                        status=str(cur["status"]),
                        rrule=str(cur["rrule"]),
                        transp=str(cur["transp"]),
                    )
                )
                cur = None
            if stack and stack[-1] == val_upper:
                stack.pop()
            continue

        if stack != ["VCALENDAR", "VEVENT"] or cur is None:
            continue

        if prop == "UID" and not cur["uid"]:
            cur["uid"] = unescape_text(val).strip()
        elif prop == "RECURRENCE-ID":
            cur["recurrence_id"] = val.strip()
        elif prop == "SUMMARY":
            cur["summary"] = unescape_text(val).strip()
        elif prop == "LOCATION":
            cur["location"] = unescape_text(val).strip()
        elif prop == "DESCRIPTION":
            cur["description"] = unescape_text(val).strip()
        elif prop == "DTSTART":
            cur["dtstart_raw"] = (params, val.strip())
        elif prop == "DTEND":
            cur["dtend_raw"] = (params, val.strip())
        elif prop == "STATUS":
            cur["status"] = val.strip().upper()
        elif prop == "RRULE":
            cur["rrule"] = val.strip()
        elif prop == "TRANSP":
            cur["transp"] = val.strip().upper()

    return events


def detect_online_mode(raw_location: str) -> tuple[bool, str | None]:
    """Determine if an event is online from its LOCATION URL."""
    loc = raw_location.strip()
    lowered = loc.lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return False, None
    host = (urllib.parse.urlsplit(loc).hostname or "").lower()
    if host == "webex.com" or host.endswith(".webex.com"):
        return True, "Online (Webex)"
    if host == "teams.microsoft.com" or host.endswith(".teams.microsoft.com"):
        return True, "Online (Teams)"
    return True, "Online"


def make_event_uid(uid_prefix: str, source_uid: str, recurrence_id: str = "") -> str:
    """Build deterministic UID independent of formatting changes."""
    digest = hashlib.sha256(f"{source_uid}|{recurrence_id}".encode("utf-8")).hexdigest()[:16]
    return f"{uid_prefix}{digest}"


def format_wsiz_event(
    raw: RawVEvent,
    config: SyncConfig,
    warnings: list[str],
) -> tuple[NormalizedEvent | None, bool]:
    """Normalize and format one RawVEvent. Returns (event, matched_wsiz_pattern)."""
    if raw.status == "CANCELLED":
        return None, False
    if raw.dtstart_raw is None:
        warnings.append(f"Skipped VEVENT UID={raw.uid or '<missing>'} without DTSTART.")
        return None, False

    source_uid = raw.uid or hashlib.sha256(f"{raw.summary}|{raw.dtstart_raw[1]}".encode("utf-8")).hexdigest()[:16]
    uid = make_event_uid(config.uid_prefix, source_uid, raw.recurrence_id)

    try:
        start_parsed = parse_ics_time(raw.dtstart_raw[1], raw.dtstart_raw[0], config.default_tz, warnings)
        if raw.dtend_raw is not None:
            end_parsed = parse_ics_time(raw.dtend_raw[1], raw.dtend_raw[0], config.default_tz, warnings)
        else:
            end_parsed = None
    except ValueError as exc:
        warnings.append(f"Skipped VEVENT UID={source_uid} with invalid date/time: {exc}")
        return None, False

    is_recurring = bool(raw.rrule)
    is_all_day = start_parsed.is_date

    start_date: datetime.date | None = None
    end_date: datetime.date | None = None
    start_dt: datetime.datetime | None = None
    end_dt: datetime.datetime | None = None
    tzid: str | None = None

    if is_all_day:
        start_date = start_parsed.date_val
        assert start_date is not None
        if end_parsed is not None and end_parsed.date_val is not None:
            end_date = end_parsed.date_val
        else:
            end_date = start_date + datetime.timedelta(days=1)
        transp = raw.transp or "TRANSPARENT"
    else:
        assert start_parsed.dt_val is not None
        if end_parsed is not None and end_parsed.dt_val is not None:
            end_aware = end_parsed.dt_val
        elif end_parsed is not None and end_parsed.date_val is not None:
            end_aware = datetime.datetime.combine(
                end_parsed.date_val,
                datetime.time.min,
                tzinfo=ZoneInfo(start_parsed.tz_name or config.default_tz),
            )
        else:
            end_aware = start_parsed.dt_val

        if is_recurring and start_parsed.tz_name and start_parsed.tz_name != "UTC":
            tzid = start_parsed.tz_name
            target_zone = ZoneInfo(tzid)
            start_dt = start_parsed.dt_val.astimezone(target_zone)
            end_dt = end_aware.astimezone(target_zone)
        else:
            start_dt = start_parsed.dt_val.astimezone(datetime.timezone.utc)
            end_dt = end_aware.astimezone(datetime.timezone.utc)
        transp = raw.transp or "OPAQUE"

    is_online, online_label = detect_online_mode(raw.location)
    raw_loc = raw.location.strip()
    raw_sum = raw.summary.strip() or "Zajęcia WSIiZ"

    match = _WSIZ_SUMMARY_RE.match(raw_sum)
    matched_wsiz = match is not None

    if match is not None:
        code = match.group("code")
        variant = match.group("variant")
        group = match.group("group")
        year = match.group("year")
        sem = match.group("sem")
        subject = match.group("subject").strip()

        type_match = _GROUP_TYPE_RE.match(group)
        type_tag = type_match.group(1) if type_match else group

        if is_online:
            summary = f"💻 [{type_tag}] {subject}"
            location = online_label or "Online"
            url: str | None = raw_loc
            desc_lines = [
                f"Tryb: {location}",
                f"Link: {raw_loc}",
                f"Grupa: {group} | Semestr: {year} {sem}",
                f"Kod: {code} {variant} {group} {year} {sem}",
            ]
        else:
            summary = f"[{type_tag}] {subject}"
            location = raw_loc
            url = None
            mode_line = f"Tryb: Stacjonarne | Sala: {raw_loc}" if raw_loc else "Tryb: Stacjonarne"
            desc_lines = [
                mode_line,
                f"Grupa: {group} | Semestr: {year} {sem}",
                f"Kod: {code} {variant} {group} {year} {sem}",
            ]
        if raw.description:
            desc_lines.append("")
            desc_lines.append(raw.description)
        description = "\n".join(desc_lines)
    else:
        if is_online:
            summary = raw_sum if raw_sum.startswith("💻") else f"💻 {raw_sum}"
            location = online_label or "Online"
            url = raw_loc
            desc_lines = [f"Tryb: {location}", f"Link: {raw_loc}"]
        else:
            summary = raw_sum
            location = raw_loc
            url = None
            desc_lines = [f"Tryb: Stacjonarne | Sala: {raw_loc}"] if raw_loc else []
        if raw.description:
            desc_lines.append(raw.description)
        description = "\n".join(desc_lines)

    reminder = config.online_reminder if is_online else None

    return (
        NormalizedEvent(
            uid=uid,
            source_uid=source_uid,
            summary=summary,
            location=location,
            description=description,
            url=url,
            is_online=is_online,
            is_all_day=is_all_day,
            is_recurring=is_recurring,
            start_date=start_date,
            end_date=end_date,
            start_dt=start_dt,
            end_dt=end_dt,
            tzid=tzid,
            rrule=raw.rrule,
            transp=transp,
            reminder=reminder,
        ),
        matched_wsiz,
    )


def render_ics(
    event: NormalizedEvent,
    dtstamp: datetime.datetime | None = None,
) -> str:
    """Render an RFC 5545 VCALENDAR payload for a single WSIiZ event."""
    if dtstamp is None:
        dtstamp = datetime.datetime.now(datetime.timezone.utc)
    dtstamp_str = dtstamp.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//KonZi//Radicale WSIiZ Sync 1.0//PL",
        "CALSCALE:GREGORIAN",
    ]

    if event.is_recurring and event.tzid == "Europe/Warsaw":
        lines.extend(VTIMEZONE_EUROPE_WARSAW)

    lines.extend(
        [
            "BEGIN:VEVENT",
            f"UID:{event.uid}",
            f"DTSTAMP:{dtstamp_str}",
        ]
    )

    if event.is_all_day:
        assert event.start_date is not None and event.end_date is not None
        lines.append(f"DTSTART;VALUE=DATE:{event.start_date.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{event.end_date.strftime('%Y%m%d')}")
    elif event.tzid:
        assert event.start_dt is not None and event.end_dt is not None
        lines.append(f"DTSTART;TZID={event.tzid}:{event.start_dt.strftime('%Y%m%dT%H%M%S')}")
        lines.append(f"DTEND;TZID={event.tzid}:{event.end_dt.strftime('%Y%m%dT%H%M%S')}")
    else:
        assert event.start_dt is not None and event.end_dt is not None
        lines.append(f"DTSTART:{event.start_dt.strftime('%Y%m%dT%H%M%SZ')}")
        lines.append(f"DTEND:{event.end_dt.strftime('%Y%m%dT%H%M%SZ')}")

    if event.rrule:
        lines.append(f"RRULE:{event.rrule}")

    lines.append(f"SUMMARY:{escape_ics_text(event.summary)}")
    if event.location:
        lines.append(f"LOCATION:{escape_ics_text(event.location)}")
    if event.description:
        lines.append(f"DESCRIPTION:{escape_ics_text(event.description)}")
    if event.url:
        lines.append(f"URL:{event.url}")

    lines.extend(
        [
            f"TRANSP:{event.transp}",
            "STATUS:CONFIRMED",
            "CLASS:PRIVATE",
            "CATEGORIES:Studia",
            "X-KONZI-MANAGED:wsiz-ics-sync",
            f"X-KONZI-SOURCE-UID:{escape_ics_text(event.source_uid)}",
        ]
    )

    if event.reminder:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:{event.reminder}",
                f"DESCRIPTION:{escape_ics_text(event.summary)}",
                "END:VALARM",
            ]
        )

    lines.extend(["END:VEVENT", "END:VCALENDAR"])

    folded: list[str] = []
    for logical in lines:
        folded.extend(fold_ics_line(logical))
    return "\r\n".join(folded) + "\r\n"


def canonicalize_ics(ics_text: str) -> tuple[object, ...]:
    """Return an order-independent component tree stripped of volatile timestamps."""
    root_children: list[tuple[object, ...]] = []
    stack: list[tuple[str, list[str], list[tuple[object, ...]]]] = []

    for line in unfold_lines(ics_text):
        if not line.strip():
            continue
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            comp_name = upper[6:].strip()
            stack.append((comp_name, [], []))
            continue
        if upper.startswith("END:"):
            comp_name = upper[4:].strip()
            if stack and stack[-1][0] == comp_name:
                name, props, children = stack.pop()
                node: tuple[object, ...] = (name, tuple(sorted(props)), tuple(sorted(children)))
                if stack:
                    stack[-1][2].append(node)
                else:
                    root_children.append(node)
            elif stack:
                stack[-1][1].append(f"MISMATCHED_END:{comp_name}")
            else:
                root_children.append((f"MISMATCHED_END:{comp_name}", (line,), ()))
            continue
        if upper.startswith(("DTSTAMP:", "LAST-MODIFIED:")):
            continue
        if stack:
            stack[-1][1].append(line)
        else:
            root_children.append(("ROOT_PROP", (line,), ()))

    while stack:
        name, props, children = stack.pop()
        unclosed: tuple[object, ...] = (f"UNCLOSED:{name}", tuple(sorted(props)), tuple(sorted(children)))
        if stack:
            stack[-1][2].append(unclosed)
        else:
            root_children.append(unclosed)

    return tuple(sorted(root_children))


def inspect_existing_event(resource: RemoteResource, uid_prefix: str) -> ExistingEvent:
    """Inspect a VEVENT resource at VEVENT scope and determine strict ownership."""
    uid = ""
    managed_marker = ""
    stack: list[str] = []
    for line in unfold_lines(resource.body):
        parsed = split_content_line(line)
        if not parsed:
            continue
        prop, _, val = parsed
        val_upper = val.strip().upper()
        if prop == "BEGIN":
            stack.append(val_upper)
            continue
        if prop == "END":
            if stack and stack[-1] == val_upper:
                stack.pop()
            continue
        if stack != ["VCALENDAR", "VEVENT"]:
            continue
        if prop == "UID" and not uid:
            uid = unescape_text(val).strip()
        elif prop == "X-KONZI-MANAGED":
            managed_marker = unescape_text(val).strip()

    is_managed = bool(uid) and uid.startswith(uid_prefix) and managed_marker == "wsiz-ics-sync"
    return ExistingEvent(
        href=resource.href,
        etag=resource.etag,
        ics_text=resource.body,
        uid=uid,
        is_managed=is_managed,
    )


def _is_retryable_transport_error(method: str, exc: BaseException) -> bool:
    """Return True if a transport failure is safe to retry for the HTTP method."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if method.upper() in ("GET", "REPORT", "HEAD", "OPTIONS"):
        return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))
    return isinstance(exc, urllib.error.URLError) and isinstance(
        exc.reason, (socket.gaierror, ConnectionRefusedError)
    )


def _urlopen_with_retry(
    req: urllib.request.Request,
    *,
    timeout: float,
    retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    """Execute ``urlopen`` with bounded retries on transient transport errors."""
    method = req.get_method()
    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    for attempt in range(len(retry_delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp.read(), resp_headers
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < len(retry_delays) and _is_retryable_transport_error(method, exc):
                sleeper(retry_delays[attempt])
                continue
            raise
    raise RuntimeError("unreachable retry loop termination")


class WsizSyncClient:
    """Minimal stdlib HTTP client for fetching source ICS and reconciling Radicale CalDAV."""

    def __init__(self, config: SyncConfig) -> None:
        self.config = config
        token = base64.b64encode(f"{config.username}:{config.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"

    def _collection_url(self, collection_path: str) -> str:
        quoted = "/".join(urllib.parse.quote(seg, safe="") for seg in collection_path.strip("/").split("/"))
        return f"{self.config.base_url}/{quoted}/"

    def _resolve_href(self, href: str) -> str:
        return urllib.parse.urljoin(f"{self.config.base_url}/", href)

    def fetch_ics_feed(self) -> str:
        req = urllib.request.Request(
            self.config.ics_url,
            method="GET",
            headers={
                "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.1",
                "User-Agent": "radicale-wsiz-sync/1.0",
            },
        )
        try:
            status, raw_bytes, _ = _urlopen_with_retry(
                req,
                timeout=self.config.timeout,
                retry_delays=self.config.retry_delays,
            )
            if status < 200 or status >= 300:
                raise SyncError(f"GET <WSIZ_ICS_URL> returned unexpected HTTP {status}")
            return raw_bytes.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise SyncError(f"GET <WSIZ_ICS_URL> failed with HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = redact_secret(str(exc), self.config.ics_url)
            raise SyncError(f"GET <WSIZ_ICS_URL> connection error: {reason}") from exc

    def _caldav_request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        req_headers = {
            "Authorization": self._auth_header,
            "User-Agent": "radicale-wsiz-sync/1.0",
        }
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
        try:
            status, raw_bytes, _ = _urlopen_with_retry(
                req,
                timeout=self.config.timeout,
                retry_delays=self.config.retry_delays,
            )
            return status, raw_bytes
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise SyncError(f"{method} {url} failed with HTTP {exc.code}: {detail[:300]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SyncError(f"{method} {url} connection error: {exc}") from exc

    def fetch_events(self) -> list[RemoteResource]:
        url = self._collection_url(self.config.target_collection)
        status, raw_body = self._caldav_request(
            "REPORT",
            url,
            body=CALENDAR_QUERY_XML.encode("utf-8"),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        if status not in (200, 207):
            raise SyncError(f"REPORT {url} returned unexpected HTTP {status}")

        try:
            root = ET.fromstring(raw_body)
        except ET.ParseError as exc:
            raise SyncError(f"Invalid XML in REPORT response from {url}: {exc}") from exc

        resources: list[RemoteResource] = []
        for resp_el in root.findall(f"{{{DAV_NS}}}response"):
            href_el = resp_el.find(f"{{{DAV_NS}}}href")
            if href_el is None or not (href_el.text or "").strip():
                continue
            href = href_el.text.strip()

            etag = ""
            payload = ""
            for propstat in resp_el.findall(f"{{{DAV_NS}}}propstat"):
                status_el = propstat.find(f"{{{DAV_NS}}}status")
                status_text = (status_el.text or "") if status_el is not None else ""
                if status_text and " 200 " not in status_text:
                    continue
                prop_el = propstat.find(f"{{{DAV_NS}}}prop")
                if prop_el is None:
                    continue
                etag_el = prop_el.find(f"{{{DAV_NS}}}getetag")
                if etag_el is not None and etag_el.text:
                    etag = etag_el.text.strip()
                data_el = prop_el.find(f"{{{CALDAV_NS}}}calendar-data")
                if data_el is not None:
                    payload = "".join(data_el.itertext())

            if payload.strip():
                resources.append(RemoteResource(href=href, etag=etag, body=payload))

        return resources

    def put_event(self, target_href_or_uid: str, ics_text: str, *, create: bool, etag: str = "") -> None:
        if create:
            url = f"{self._collection_url(self.config.target_collection)}{urllib.parse.quote(target_href_or_uid)}.ics"
            headers = {
                "Content-Type": "text/calendar; charset=utf-8",
                "If-None-Match": "*",
            }
        else:
            url = self._resolve_href(target_href_or_uid)
            headers = {"Content-Type": "text/calendar; charset=utf-8"}
            if etag:
                headers["If-Match"] = etag

        status, _ = self._caldav_request("PUT", url, body=ics_text.encode("utf-8"), headers=headers)
        if status not in (200, 201, 204):
            raise SyncError(f"PUT {url} returned unexpected HTTP {status}")

    def delete_event(self, href: str, etag: str = "") -> None:
        url = self._resolve_href(href)
        headers: dict[str, str] = {}
        if etag:
            headers["If-Match"] = etag
        status, _ = self._caldav_request("DELETE", url, headers=headers)
        if status not in (200, 204):
            raise SyncError(f"DELETE {url} returned unexpected HTTP {status}")


def reconcile(
    client: WsizSyncClient,
    config: SyncConfig,
    *,
    dry_run: bool = False,
    allow_empty_source: bool = False,
    dtstamp: datetime.datetime | None = None,
) -> SyncStats:
    """Execute one fail-closed Outlook ICS -> Radicale CalDAV sync cycle."""
    stats = SyncStats(dry_run=dry_run)

    # Phase 1: Read both sources completely before any write or delete.
    raw_ics = client.fetch_ics_feed()
    raw_events = parse_outlook_ics(raw_ics)
    existing_resources = client.fetch_events()

    stats.events_fetched = len(raw_events)
    stats.existing_total = len(existing_resources)

    desired_events: dict[str, NormalizedEvent] = {}
    for raw in raw_events:
        if raw.status == "CANCELLED":
            stats.events_cancelled_skipped += 1
            continue
        formatted, matched_wsiz = format_wsiz_event(raw, config, stats.warnings)
        if formatted is None:
            continue
        if matched_wsiz:
            stats.events_formatted_wsiz += 1
        else:
            stats.events_fallback_plain += 1
        if formatted.is_online:
            stats.events_online += 1
        else:
            stats.events_onsite += 1
        desired_events[formatted.uid] = formatted

    stats.events_desired = len(desired_events)

    existing_managed: dict[str, ExistingEvent] = {}
    for res in existing_resources:
        existing = inspect_existing_event(res, config.uid_prefix)
        if not existing.is_managed:
            stats.preserved_manual += 1
            continue
        stats.existing_managed += 1
        existing_managed[existing.uid] = existing

    if stats.events_desired == 0 and stats.existing_managed > 0 and not allow_empty_source:
        raise EmptySourceGuardError(
            "Source WSIiZ ICS feed returned 0 active events while "
            f"{stats.existing_managed} managed event(s) exist in target calendar. "
            "Aborting with zero changes (pass --allow-empty-source to override)."
        )

    # Phase 2: Reconcile creates, updates, and managed-only deletions.
    for uid in sorted(desired_events):
        event = desired_events[uid]
        desired_ics = render_ics(event, dtstamp=dtstamp)
        current = existing_managed.get(uid)

        if current is None:
            stats.created += 1
            if not dry_run:
                client.put_event(uid, desired_ics, create=True)
        elif canonicalize_ics(current.ics_text) != canonicalize_ics(desired_ics):
            stats.updated += 1
            if not dry_run:
                client.put_event(current.href, desired_ics, create=False, etag=current.etag)
        else:
            stats.unchanged += 1

    for uid in sorted(existing_managed):
        if uid not in desired_events:
            current = existing_managed[uid]
            stats.deleted += 1
            if not dry_run:
                client.delete_event(current.href, etag=current.etag)

    return stats


def notify_failure(config: SyncConfig, message: str) -> None:
    """Best-effort alert via homelab-notify (always redacts secret ICS URL)."""
    notify_path = Path(config.notify_bin)
    if not notify_path.is_file():
        return
    safe_msg = redact_secret(message, config.ics_url)[:500]
    try:
        subprocess.run(
            [
                str(notify_path),
                "-t",
                config.notify_topic,
                "-p",
                "high",
                "-T",
                "Radicale WSIiZ sync failed",
                "-g",
                "warning,calendar",
                safe_msg,
            ],
            check=False,
            timeout=15,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync WSIiZ Outlook ICS feed into an isolated Radicale CalDAV calendar."
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help=f"Path to KEY=VALUE environment file (default: {DEFAULT_ENV_PATH} if present)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute changes without issuing any PUT or DELETE requests.",
    )
    parser.add_argument(
        "--allow-empty-source",
        action="store_true",
        help="Allow deleting managed events even when the ICS feed contains 0 active events.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON summary.",
    )
    parser.add_argument(
        "--notify-on-error",
        action="store_true",
        help="Send an ntfy alert via homelab-notify if synchronization fails.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP request timeout in seconds (default: 20).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env_arg = args.env_file
    if env_arg is None and os.environ.get("RADICALE_WSIZ_SYNC_ENV", "").strip():
        env_arg = Path(os.environ["RADICALE_WSIZ_SYNC_ENV"].strip())

    config: SyncConfig | None = None
    try:
        config = load_config(env_arg, timeout=args.timeout)
        client = WsizSyncClient(config)
        stats = reconcile(
            client,
            config,
            dry_run=args.dry_run,
            allow_empty_source=args.allow_empty_source,
        )
    except EmptySourceGuardError as exc:
        safe_err = redact_secret(str(exc), config.ics_url if config else "")
        if args.notify_on_error and not args.dry_run and config is not None:
            notify_failure(config, safe_err)
        print(f"ERROR: {safe_err}", file=sys.stderr)
        return 2
    except (SyncError, FileNotFoundError, OSError) as exc:
        safe_err = redact_secret(str(exc), config.ics_url if config else "")
        if args.notify_on_error and not args.dry_run and config is not None:
            notify_failure(config, safe_err)
        print(f"ERROR: {safe_err}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2))
    else:
        prefix = "[DRY-RUN] " if stats.dry_run else ""
        print(
            f"{prefix}fetched={stats.events_fetched} desired={stats.events_desired} "
            f"(online={stats.events_online}, onsite={stats.events_onsite}, "
            f"wsiz={stats.events_formatted_wsiz}, fallback={stats.events_fallback_plain}) "
            f"created={stats.created} updated={stats.updated} unchanged={stats.unchanged} "
            f"deleted={stats.deleted} preserved_manual={stats.preserved_manual} "
            f"warnings={len(stats.warnings)}"
        )
        for warn in stats.warnings:
            print(f"WARN: {warn}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
