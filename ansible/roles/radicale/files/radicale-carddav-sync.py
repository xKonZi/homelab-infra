#!/usr/bin/env python3
# Managed by Ansible (homelab-infra, role: radicale)
"""Sync birthdays and anniversaries from Radicale CardDAV into a CalDAV calendar.

Reads vCard 3.0/4.0 items from a configured CardDAV address book over HTTP REPORT
and reconciles recurring yearly VEVENT entries (with VALARM reminders) into a
target CalDAV calendar. Only events carrying both the configured UID prefix and
``X-KONZI-MANAGED:carddav-sync`` are ever updated or deleted.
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
from typing import Iterable

DEFAULT_ENV_PATH = Path("/etc/radicale-sync/env")
DEFAULT_REMINDERS = "-P6DT6H,-PT6H"
DEFAULT_UID_PREFIX = "konzi-carddav-sync-"
DEFAULT_NOTIFY_BIN = "/usr/local/bin/homelab-notify"
DEFAULT_NOTIFY_TOPIC = "alerts"
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)
DEFAULT_ANCHOR_YEAR = 2000

DAV_NS = "DAV:"
CARDDAV_NS = "urn:ietf:params:xml:ns:carddav"
CALDAV_NS = "urn:ietf:params:xml:ns:caldav"

ADDRESSBOOK_QUERY_XML = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:addressbook-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
    "  <D:prop>"
    "    <D:getetag/>"
    "    <C:address-data/>"
    "  </D:prop>"
    "</C:addressbook-query>"
)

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

_UNESCAPE_RE = re.compile(r"\\([\\,;nN])")
_APPLE_LABEL_RE = re.compile(r"^_\$!<(.*)>!\$_$")
_DATE_FULL_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})(?:[T ].*)?$")
_DATE_YEARLESS_RE = re.compile(r"^--(\d{2})-?(\d{2})(?:[T ].*)?$")
_DURATION_RE = re.compile(r"^[+-]?P(?:(\d+)W|(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$")


class SyncError(Exception):
    """Raised on fatal HTTP, XML, or configuration errors (fail-closed)."""


class EmptySourceGuardError(SyncError):
    """Raised when the source address book returns zero contacts unexpectedly."""


@dataclasses.dataclass(frozen=True)
class SyncConfig:
    """Runtime configuration for CardDAV -> CalDAV reconciliation."""

    base_url: str
    username: str
    password: str
    contacts_collection: str
    target_collection: str
    reminders: tuple[str, ...]
    uid_prefix: str
    notify_bin: str
    notify_topic: str
    timeout: float = 15.0
    retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS


@dataclasses.dataclass(frozen=True)
class ContactEvent:
    """Normalized birthday, anniversary, or custom occasion extracted from vCard."""

    uid: str
    source_uid: str
    kind: str  # "bday" | "anniversary" | "custom" | "occasion"
    label: str
    display_name: str
    month: int
    day: int
    year: int | None


@dataclasses.dataclass(frozen=True)
class RemoteResource:
    """Raw resource returned from a WebDAV/CalDAV/CardDAV REPORT query."""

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
    """Aggregate execution counters (free of PII)."""

    contacts_fetched: int = 0
    contacts_parsed: int = 0
    contacts_skipped_no_name: int = 0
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
            "contacts_fetched": self.contacts_fetched,
            "contacts_parsed": self.contacts_parsed,
            "contacts_skipped_no_name": self.contacts_skipped_no_name,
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


def parse_reminders(raw_value: str) -> tuple[str, ...]:
    """Parse and validate comma-separated RFC 5545 trigger durations."""
    items = tuple(item.strip() for item in raw_value.split(",") if item.strip())
    for item in items:
        if item in ("P", "+P", "-P", "PT", "+PT", "-PT") or not _DURATION_RE.match(item):
            raise SyncError(f"Invalid RFC 5545 reminder trigger duration: {item!r}")
    return items


def load_config(env_file: Path | None, timeout: float = 15.0) -> SyncConfig:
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
        "RADICALE_SYNC_CONTACTS_COLLECTION",
        "RADICALE_SYNC_TARGET_COLLECTION",
        "RADICALE_SYNC_REMINDERS",
        "RADICALE_SYNC_UID_PREFIX",
        "RADICALE_SYNC_NOTIFY_BIN",
        "RADICALE_SYNC_NOTIFY_TOPIC",
    ):
        if key in os.environ and os.environ[key].strip():
            merged[key] = os.environ[key].strip()

    required = (
        "RADICALE_BASE_URL",
        "RADICALE_SYNC_USER",
        "RADICALE_SYNC_PASSWORD",
        "RADICALE_SYNC_CONTACTS_COLLECTION",
        "RADICALE_SYNC_TARGET_COLLECTION",
    )
    missing = [key for key in required if not merged.get(key, "").strip()]
    if missing:
        raise SyncError(f"Missing required configuration keys: {', '.join(missing)}")

    contacts_col = merged["RADICALE_SYNC_CONTACTS_COLLECTION"].strip("/")
    target_col = merged["RADICALE_SYNC_TARGET_COLLECTION"].strip("/")
    if contacts_col == target_col:
        raise SyncError("Contacts and target collections must not be identical.")

    uid_prefix = merged.get("RADICALE_SYNC_UID_PREFIX", DEFAULT_UID_PREFIX).strip()
    if not uid_prefix:
        raise SyncError("RADICALE_SYNC_UID_PREFIX must not be empty.")

    reminders = parse_reminders(merged.get("RADICALE_SYNC_REMINDERS", DEFAULT_REMINDERS))

    return SyncConfig(
        base_url=merged["RADICALE_BASE_URL"].strip().rstrip("/"),
        username=merged["RADICALE_SYNC_USER"].strip(),
        password=merged["RADICALE_SYNC_PASSWORD"],
        contacts_collection=contacts_col,
        target_collection=target_col,
        reminders=reminders,
        uid_prefix=uid_prefix,
        notify_bin=merged.get("RADICALE_SYNC_NOTIFY_BIN", DEFAULT_NOTIFY_BIN).strip(),
        notify_topic=merged.get("RADICALE_SYNC_NOTIFY_TOPIC", DEFAULT_NOTIFY_TOPIC).strip(),
        timeout=timeout,
    )


def unfold_lines(text: str) -> list[str]:
    """Unfold RFC 6350/5545 folded lines (CRLF or LF + space/tab)."""
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return [line for line in unfolded if line != ""]


def split_content_line(line: str) -> tuple[str | None, str, dict[str, str], str] | None:
    """Parse ``[group.]NAME[;PARAM=VAL...]:VALUE`` respecting quoted params."""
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

    # Split head on semicolons outside double quotes.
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

    name_token = parts[0].strip()
    group: str | None = None
    if "." in name_token:
        group, prop_name = name_token.split(".", 1)
        group = group.strip().lower()
    else:
        prop_name = name_token

    params: dict[str, str] = {}
    for raw_param in parts[1:]:
        if "=" in raw_param:
            p_key, p_val = raw_param.split("=", 1)
            params[p_key.strip().upper()] = p_val.strip().strip('"')
        elif raw_param.strip():
            params[raw_param.strip().upper()] = ""

    return group, prop_name.strip().upper(), params, value


def unescape_text(value: str) -> str:
    """Unescape RFC 6350/5545 backslash sequences."""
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
    max_bytes = limit

    for ch in line:
        ch_len = len(ch.encode("utf-8"))
        if current_bytes + ch_len > max_bytes and current_chars:
            chunks.append("".join(current_chars))
            current_chars = [" ", ch]
            current_bytes = 1 + ch_len
            max_bytes = limit
        else:
            current_chars.append(ch)
            current_bytes += ch_len

    if current_chars:
        chunks.append("".join(current_chars))
    return chunks


def parse_vcard_date(raw_value: str, params: dict[str, str]) -> tuple[int | None, int, int] | None:
    """Parse vCard 3.0/4.0 date values (full, basic, timestamp, or yearless)."""
    val = raw_value.strip()
    if not val:
        return None

    omit_year = params.get("X-APPLE-OMIT-YEAR", "").strip()

    m_yearless = _DATE_YEARLESS_RE.match(val)
    if m_yearless:
        month = int(m_yearless.group(1))
        day = int(m_yearless.group(2))
        datetime.date(DEFAULT_ANCHOR_YEAR, month, day)
        return None, month, day

    m_full = _DATE_FULL_RE.match(val)
    if m_full:
        year_str, month_str, day_str = m_full.groups()
        year_val: int | None = int(year_str)
        month = int(month_str)
        day = int(day_str)
        check_year = year_val if year_val and year_val > 0 else DEFAULT_ANCHOR_YEAR
        datetime.date(check_year, month, day)
        if omit_year and (omit_year == year_str or (omit_year.isdigit() and int(omit_year) == year_val)):
            year_val = None
        return year_val, month, day

    raise ValueError(f"Unsupported date format: {val!r}")


def _extract_display_name(props: list[tuple[str | None, str, dict[str, str], str]]) -> str:
    """Resolve contact display name in priority order: FN -> N -> NICKNAME."""
    for _, prop, _, val in props:
        if prop == "FN":
            cleaned = unescape_text(val).strip()
            if cleaned:
                return cleaned

    for _, prop, _, val in props:
        if prop == "N":
            # N:Family;Given;Additional;Prefix;Suffix
            segments = [unescape_text(s).strip() for s in val.split(";")]
            family = segments[0] if len(segments) > 0 else ""
            given = segments[1] if len(segments) > 1 else ""
            full = " ".join(part for part in (given, family) if part)
            if full:
                return full

    for _, prop, _, val in props:
        if prop == "NICKNAME":
            cleaned = unescape_text(val).strip()
            if cleaned:
                return cleaned

    return ""


def _normalize_ab_label(raw_label: str) -> tuple[str, str]:
    """Normalize Apple/DAVx5 X-ABLabel into (kind, display_label)."""
    cleaned = unescape_text(raw_label).strip()
    match = _APPLE_LABEL_RE.match(cleaned)
    if match:
        cleaned = match.group(1).strip()

    lowered = cleaned.lower()
    if lowered in ("anniversary", "rocznica"):
        return "anniversary", "Rocznica"
    if lowered in ("", "other", "inne", "inna"):
        return "occasion", "Okazja"
    return "custom", cleaned


def make_event_uid(uid_prefix: str, source_uid: str, kind: str, event_key: str) -> str:
    """Build a stable deterministic UID independent of contact name or itemN numbering."""
    digest = hashlib.sha256(f"{source_uid}|{kind}|{event_key}".encode("utf-8")).hexdigest()[:16]
    return f"{uid_prefix}{digest}"


def parse_vcard_events(
    vcard_text: str,
    uid_prefix: str = DEFAULT_UID_PREFIX,
    fallback_id: str = "",
) -> tuple[list[ContactEvent], bool, list[str]]:
    """Extract normalized events from a single vCard resource.

    Returns ``(events, has_display_name, warnings)``.
    """
    warnings: list[str] = []
    parsed_lines: list[tuple[str | None, str, dict[str, str], str]] = []
    in_vcard = False

    for line in unfold_lines(vcard_text):
        parsed = split_content_line(line)
        if not parsed:
            continue
        _, prop, _, val = parsed
        if prop == "BEGIN" and val.strip().upper() == "VCARD":
            in_vcard = True
            continue
        if prop == "END" and val.strip().upper() == "VCARD":
            break
        if in_vcard:
            parsed_lines.append(parsed)

    if not parsed_lines:
        return [], False, ["Skipped empty or non-VCARD payload."]

    # Ignore standalone group vCards if any ever appear.
    for _, prop, _, val in parsed_lines:
        if prop in ("KIND", "X-ADDRESSBOOKSERVER-KIND") and val.strip().lower() == "group":
            return [], True, []

    source_uid = ""
    for _, prop, _, val in parsed_lines:
        if prop == "UID" and val.strip():
            source_uid = unescape_text(val).strip()
            break
    if not source_uid:
        basis = fallback_id or vcard_text
        source_uid = "sha256-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]

    display_name = _extract_display_name(parsed_lines)
    if not display_name:
        warnings.append(f"Skipped contact UID={source_uid} without FN/N/NICKNAME.")
        return [], False, warnings

    ab_labels: dict[str, str] = {}
    for grp, prop, _, val in parsed_lines:
        if grp and prop == "X-ABLABEL":
            ab_labels[grp] = val

    events_by_uid: dict[str, ContactEvent] = {}

    for grp, prop, params, val in parsed_lines:
        if prop not in ("BDAY", "ANNIVERSARY", "X-ABDATE"):
            continue

        try:
            parsed_date = parse_vcard_date(val, params)
        except ValueError as exc:
            warnings.append(f"Ignored invalid {prop} date on contact UID={source_uid}: {exc}")
            continue

        if parsed_date is None:
            continue
        year, month, day = parsed_date

        if prop == "BDAY":
            kind = "bday"
            label = "Urodziny"
            event_key = "bday"
        elif prop == "ANNIVERSARY":
            kind = "anniversary"
            label = "Rocznica"
            event_key = f"anniversary:{month:02d}-{day:02d}"
        else:
            raw_lbl = ab_labels.get(grp, "") if grp else ""
            kind, label = _normalize_ab_label(raw_lbl)
            if kind == "anniversary":
                event_key = f"anniversary:{month:02d}-{day:02d}"
            elif kind == "custom":
                event_key = f"custom:{label.lower()}:{month:02d}-{day:02d}"
            else:
                event_key = f"occasion:{month:02d}-{day:02d}"

        event_uid = make_event_uid(uid_prefix, source_uid, kind, event_key)
        events_by_uid[event_uid] = ContactEvent(
            uid=event_uid,
            source_uid=source_uid,
            kind=kind,
            label=label,
            display_name=display_name,
            month=month,
            day=day,
            year=year,
        )

    return list(events_by_uid.values()), True, warnings


def build_event_summary(event: ContactEvent) -> str:
    """Format calendar event SUMMARY for a contact event."""
    if event.kind == "bday":
        return f"🎂 Urodziny: {event.display_name}"
    if event.kind == "anniversary":
        return f"🎉 Rocznica: {event.display_name}"
    if event.kind == "custom":
        return f"📅 {event.label}: {event.display_name}"
    return f"📅 Okazja: {event.display_name}"


def render_ics(
    event: ContactEvent,
    reminders: Iterable[str],
    dtstamp: datetime.datetime | None = None,
) -> str:
    """Render an RFC 5545 VCALENDAR payload for a single recurring yearly event."""
    if dtstamp is None:
        dtstamp = datetime.datetime.now(datetime.timezone.utc)
    dtstamp_str = dtstamp.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    anchor_year = event.year if event.year is not None else DEFAULT_ANCHOR_YEAR
    start_date = datetime.date(anchor_year, event.month, event.day)
    end_date = start_date + datetime.timedelta(days=1)

    summary = build_event_summary(event)
    description: str | None = None
    if event.year is not None:
        prefix = "Rocznik" if event.kind == "bday" else "Rok"
        description = f"{prefix}: {event.year}"

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//KonZi//Radicale CardDAV Sync 1.0//PL",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{event.uid}",
        f"DTSTAMP:{dtstamp_str}",
        f"DTSTART;VALUE=DATE:{start_date.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}",
        "RRULE:FREQ=YEARLY",
        f"SUMMARY:{escape_ics_text(summary)}",
    ]
    if description is not None:
        lines.append(f"DESCRIPTION:{escape_ics_text(description)}")
    lines.extend(
        [
            "TRANSP:TRANSPARENT",
            "STATUS:CONFIRMED",
            "CLASS:PRIVATE",
            "CATEGORIES:Rocznice i Okazje",
            "X-KONZI-MANAGED:carddav-sync",
            f"X-KONZI-SOURCE-UID:{escape_ics_text(event.source_uid)}",
        ]
    )

    for trigger in reminders:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:{trigger}",
                f"DESCRIPTION:{escape_ics_text(summary)}",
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


def inspect_existing_event(
    resource: RemoteResource,
    uid_prefix: str,
) -> ExistingEvent:
    """Inspect a VEVENT resource at VEVENT scope and determine strict ownership."""
    uid = ""
    managed_marker = ""
    stack: list[str] = []
    for line in unfold_lines(resource.body):
        parsed = split_content_line(line)
        if not parsed:
            continue
        _, prop, _, val = parsed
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

    is_managed = bool(uid) and uid.startswith(uid_prefix) and managed_marker == "carddav-sync"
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


class RadicaleDAVClient:
    """Minimal stdlib CardDAV/CalDAV HTTP client using Basic authentication."""

    def __init__(self, config: SyncConfig) -> None:
        self.config = config
        token = base64.b64encode(f"{config.username}:{config.password}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"

    def _collection_url(self, collection_path: str) -> str:
        quoted = "/".join(urllib.parse.quote(seg, safe="") for seg in collection_path.strip("/").split("/"))
        return f"{self.config.base_url}/{quoted}/"

    def _resolve_href(self, href: str) -> str:
        return urllib.parse.urljoin(f"{self.config.base_url}/", href)

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        req_headers = {
            "Authorization": self._auth_header,
            "User-Agent": "radicale-carddav-sync/1.0",
        }
        if headers:
            req_headers.update(headers)

        req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
        try:
            status, raw_bytes, resp_headers = _urlopen_with_retry(
                req,
                timeout=self.config.timeout,
                retry_delays=self.config.retry_delays,
            )
            return status, raw_bytes, resp_headers
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise SyncError(f"{method} {url} failed with HTTP {exc.code}: {detail[:300]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SyncError(f"{method} {url} connection error: {exc}") from exc

    def _report(self, collection_path: str, query_xml: str, data_tag: str) -> list[RemoteResource]:
        url = self._collection_url(collection_path)
        status, raw_body, _ = self._request(
            "REPORT",
            url,
            body=query_xml.encode("utf-8"),
            headers={
                "Depth": "1",
                "Content-Type": "application/xml; charset=utf-8",
            },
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
                data_el = prop_el.find(data_tag)
                if data_el is not None:
                    payload = "".join(data_el.itertext())

            if payload.strip():
                resources.append(RemoteResource(href=href, etag=etag, body=payload))

        return resources

    def fetch_vcards(self) -> list[RemoteResource]:
        return self._report(
            self.config.contacts_collection,
            ADDRESSBOOK_QUERY_XML,
            f"{{{CARDDAV_NS}}}address-data",
        )

    def fetch_events(self) -> list[RemoteResource]:
        return self._report(
            self.config.target_collection,
            CALENDAR_QUERY_XML,
            f"{{{CALDAV_NS}}}calendar-data",
        )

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

        status, _, _ = self._request("PUT", url, body=ics_text.encode("utf-8"), headers=headers)
        if status not in (200, 201, 204):
            raise SyncError(f"PUT {url} returned unexpected HTTP {status}")

    def delete_event(self, href: str, etag: str = "") -> None:
        url = self._resolve_href(href)
        headers: dict[str, str] = {}
        if etag:
            headers["If-Match"] = etag
        status, _, _ = self._request("DELETE", url, headers=headers)
        if status not in (200, 204):
            raise SyncError(f"DELETE {url} returned unexpected HTTP {status}")


def reconcile(
    client: RadicaleDAVClient,
    config: SyncConfig,
    *,
    dry_run: bool = False,
    allow_empty_source: bool = False,
    dtstamp: datetime.datetime | None = None,
) -> SyncStats:
    """Execute one full fail-closed CardDAV -> CalDAV reconciliation cycle."""
    stats = SyncStats(dry_run=dry_run)

    # Phase 1: Read-only fetch of both collections before any write or delete.
    vcard_resources = client.fetch_vcards()
    event_resources = client.fetch_events()

    stats.contacts_fetched = len(vcard_resources)
    stats.existing_total = len(event_resources)

    desired_events: dict[str, ContactEvent] = {}
    for res in vcard_resources:
        events, has_name, warnings = parse_vcard_events(
            res.body,
            uid_prefix=config.uid_prefix,
            fallback_id=res.href,
        )
        stats.warnings.extend(warnings)
        if not has_name:
            stats.contacts_skipped_no_name += 1
            continue
        stats.contacts_parsed += 1
        for event in events:
            desired_events[event.uid] = event

    stats.events_desired = len(desired_events)

    existing_managed: dict[str, ExistingEvent] = {}
    for res in event_resources:
        existing = inspect_existing_event(res, config.uid_prefix)
        if not existing.is_managed:
            stats.preserved_manual += 1
            continue
        stats.existing_managed += 1
        existing_managed[existing.uid] = existing

    # Fail-closed guard against accidental source wipe / misconfigured empty address book.
    if stats.contacts_fetched == 0 and stats.existing_managed > 0 and not allow_empty_source:
        raise EmptySourceGuardError(
            "Source CardDAV collection returned 0 contacts while "
            f"{stats.existing_managed} managed event(s) exist in target calendar. "
            "Aborting with zero changes (pass --allow-empty-source to override)."
        )

    # Phase 2: Compute and apply creates, updates, and managed-only deletions.
    for uid in sorted(desired_events):
        event = desired_events[uid]
        desired_ics = render_ics(event, config.reminders, dtstamp=dtstamp)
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
    """Best-effort alert via homelab-notify; never masks the original exit code."""
    notify_path = Path(config.notify_bin)
    if not notify_path.is_file():
        return
    try:
        subprocess.run(
            [
                str(notify_path),
                "-t",
                config.notify_topic,
                "-p",
                "high",
                "-T",
                "Radicale CardDAV sync failed",
                "-g",
                "warning,calendar",
                message[:500],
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
        description="Sync birthdays and anniversaries from Radicale CardDAV into CalDAV."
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
        help="Allow deleting managed events even when CardDAV returns 0 contacts.",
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
        default=15.0,
        help="HTTP request timeout in seconds (default: 15).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env_arg = args.env_file
    if env_arg is None and os.environ.get("RADICALE_SYNC_ENV", "").strip():
        env_arg = Path(os.environ["RADICALE_SYNC_ENV"].strip())

    config: SyncConfig | None = None
    try:
        config = load_config(env_arg, timeout=args.timeout)
        client = RadicaleDAVClient(config)
        stats = reconcile(
            client,
            config,
            dry_run=args.dry_run,
            allow_empty_source=args.allow_empty_source,
        )
    except EmptySourceGuardError as exc:
        if args.notify_on_error and not args.dry_run and config is not None:
            notify_failure(config, str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except (SyncError, FileNotFoundError, OSError) as exc:
        if args.notify_on_error and not args.dry_run and config is not None:
            notify_failure(config, str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2))
    else:
        prefix = "[DRY-RUN] " if stats.dry_run else ""
        print(
            f"{prefix}contacts={stats.contacts_parsed}/{stats.contacts_fetched} "
            f"desired={stats.events_desired} created={stats.created} "
            f"updated={stats.updated} unchanged={stats.unchanged} "
            f"deleted={stats.deleted} preserved_manual={stats.preserved_manual} "
            f"warnings={len(stats.warnings)}"
        )
        for warn in stats.warnings:
            print(f"WARN: {warn}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
