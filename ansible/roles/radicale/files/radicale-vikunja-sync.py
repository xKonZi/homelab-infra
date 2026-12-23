#!/usr/bin/env python3
# Managed by Ansible (homelab-infra, role: radicale)
"""Sync open dated Vikunja tasks into an isolated Radicale CalDAV calendar.

Fetches open tasks (``done = false``) from the Vikunja REST API using a narrow
read-only API token, skips undated "tails", maps UTC/offset due dates into the
configured local timezone, shifts overdue tasks onto today's date with a compact
``!-{days}d `` prefix so they never disappear into the past, and reconciles
all-day VEVENT entries into Radicale CalDAV. Only events carrying both the
configured UID prefix and ``X-KONZI-MANAGED:vikunja-sync`` are ever modified or
deleted; manual events (such as timed exams) in the same collection are strictly
preserved.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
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
from collections.abc import Callable, Iterable
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ENV_PATH = Path("/etc/radicale-vikunja-sync/env")
DEFAULT_UID_PREFIX = "konzi-vikunja-sync-"
DEFAULT_REMINDERS = ""
DEFAULT_TZ = "Europe/Warsaw"
DEFAULT_NOTIFY_BIN = "/usr/local/bin/homelab-notify"
DEFAULT_NOTIFY_TOPIC = "alerts"
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)
MAX_VIKUNJA_PAGES = 100
VIKUNJA_PER_PAGE = 100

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

_UNESCAPE_RE = re.compile(r"\\([\\,;nN])")
_DURATION_RE = re.compile(r"^[+-]?P(?:(\d+)W|(?:\d+D)?(?:T(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$")
_PLAIN_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


class SyncError(Exception):
    """Raised on fatal HTTP, XML, JSON, or configuration errors (fail-closed)."""


@dataclasses.dataclass(frozen=True)
class SyncConfig:
    """Runtime configuration for Vikunja -> Radicale CalDAV sync."""

    base_url: str
    username: str
    password: str
    vikunja_base_url: str
    vikunja_api_token: str
    target_collection: str
    uid_prefix: str
    reminders: tuple[str, ...]
    default_tz: str
    notify_bin: str
    notify_topic: str
    timeout: float = 20.0
    retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS


@dataclasses.dataclass(frozen=True)
class DeadlineEvent:
    """Normalized all-day deadline event derived from an open Vikunja task."""

    uid: str
    task_id: int
    summary: str
    description: str
    event_date: datetime.date
    due_date: datetime.date
    overdue_days: int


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

    tasks_fetched: int = 0
    tasks_skipped_done: int = 0
    tasks_skipped_undated: int = 0
    tasks_skipped_invalid: int = 0
    events_desired: int = 0
    events_overdue: int = 0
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
            "tasks_fetched": self.tasks_fetched,
            "tasks_skipped_done": self.tasks_skipped_done,
            "tasks_skipped_undated": self.tasks_skipped_undated,
            "tasks_skipped_invalid": self.tasks_skipped_invalid,
            "events_desired": self.events_desired,
            "events_overdue": self.events_overdue,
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


def redact_secrets(text: str, *, api_token: str = "", password: str = "") -> str:
    """Mask sensitive tokens and passwords if they ever appear in error output."""
    masked = text
    if api_token:
        masked = masked.replace(api_token, "<VIKUNJA_API_TOKEN>")
    if password:
        masked = masked.replace(password, "<RADICALE_SYNC_PASSWORD>")
    return masked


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
        "RADICALE_VIKUNJA_BASE_URL",
        "RADICALE_VIKUNJA_API_TOKEN",
        "RADICALE_VIKUNJA_TARGET_COLLECTION",
        "RADICALE_VIKUNJA_UID_PREFIX",
        "RADICALE_VIKUNJA_REMINDERS",
        "RADICALE_VIKUNJA_DEFAULT_TZ",
        "RADICALE_SYNC_NOTIFY_BIN",
        "RADICALE_SYNC_NOTIFY_TOPIC",
    ):
        if key in os.environ and os.environ[key].strip():
            merged[key] = os.environ[key].strip()

    required = (
        "RADICALE_BASE_URL",
        "RADICALE_SYNC_USER",
        "RADICALE_SYNC_PASSWORD",
        "RADICALE_VIKUNJA_BASE_URL",
        "RADICALE_VIKUNJA_API_TOKEN",
        "RADICALE_VIKUNJA_TARGET_COLLECTION",
    )
    missing = [key for key in required if not merged.get(key, "").strip()]
    if missing:
        raise SyncError(f"Missing required configuration keys: {', '.join(missing)}")

    uid_prefix = merged.get("RADICALE_VIKUNJA_UID_PREFIX", DEFAULT_UID_PREFIX).strip()
    if not uid_prefix:
        raise SyncError("RADICALE_VIKUNJA_UID_PREFIX must not be empty.")

    default_tz = merged.get("RADICALE_VIKUNJA_DEFAULT_TZ", DEFAULT_TZ).strip()
    try:
        ZoneInfo(default_tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise SyncError(f"Invalid timezone {default_tz!r}: {exc}") from exc

    reminders = parse_reminders(merged.get("RADICALE_VIKUNJA_REMINDERS", DEFAULT_REMINDERS))

    return SyncConfig(
        base_url=merged["RADICALE_BASE_URL"].strip().rstrip("/"),
        username=merged["RADICALE_SYNC_USER"].strip(),
        password=merged["RADICALE_SYNC_PASSWORD"],
        vikunja_base_url=merged["RADICALE_VIKUNJA_BASE_URL"].strip().rstrip("/"),
        vikunja_api_token=merged["RADICALE_VIKUNJA_API_TOKEN"].strip(),
        target_collection=merged["RADICALE_VIKUNJA_TARGET_COLLECTION"].strip("/"),
        uid_prefix=uid_prefix,
        reminders=reminders,
        default_tz=default_tz,
        notify_bin=merged.get("RADICALE_SYNC_NOTIFY_BIN", DEFAULT_NOTIFY_BIN).strip(),
        notify_topic=merged.get("RADICALE_SYNC_NOTIFY_TOPIC", DEFAULT_NOTIFY_TOPIC).strip(),
        timeout=timeout,
    )


class _HtmlToTextParser(HTMLParser):
    """Minimal stdlib HTML-to-plain-text converter for Vikunja task descriptions."""

    _BLOCK_START_TAGS = frozenset({"p", "div", "blockquote", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"})
    _BLOCK_END_TAGS = frozenset({"p", "div", "li", "blockquote", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignored_depth = 0

    def _ensure_newline(self) -> None:
        if self._parts and not self._parts[-1].endswith("\n"):
            self._parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        lowered = tag.lower()
        if lowered in ("script", "style"):
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if lowered == "br":
            self._parts.append("\n")
        elif lowered == "li":
            self._ensure_newline()
            self._parts.append("- ")
        elif lowered in self._BLOCK_START_TAGS:
            self._ensure_newline()

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in ("script", "style") and self._ignored_depth:
            self._ignored_depth -= 1
            return
        if self._ignored_depth:
            return
        if lowered in self._BLOCK_END_TAGS:
            self._ensure_newline()

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts).replace("\r\n", "\n").replace("\r", "\n")
        lines = [line.rstrip() for line in raw.split("\n")]
        normalized = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines))
        return normalized.strip()


def strip_html(raw_html: object) -> str:
    """Convert Vikunja HTML description into clean plain text."""
    if not isinstance(raw_html, str) or not raw_html.strip():
        return ""
    parser = _HtmlToTextParser()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def parse_vikunja_due_date(raw_value: object, tz: ZoneInfo) -> datetime.date | None:
    """Parse Vikunja ``due_date`` into a local calendar date, or None if unset."""
    if not isinstance(raw_value, str):
        return None
    val = raw_value.strip()
    if not val:
        return None

    if _PLAIN_DATE_RE.match(val):
        parsed_date = datetime.date.fromisoformat(val)
        return None if parsed_date.year <= 1 else parsed_date

    iso_val = f"{val[:-1]}+00:00" if val.endswith(("Z", "z")) else val
    parsed_dt = datetime.datetime.fromisoformat(iso_val)
    if parsed_dt.year <= 1:
        return None
    local_dt = parsed_dt.astimezone(tz) if parsed_dt.tzinfo is not None else parsed_dt
    local_date = local_dt.date()
    return None if local_date.year <= 1 else local_date


def build_deadline_event(
    task: dict[str, object],
    *,
    uid_prefix: str,
    tz: ZoneInfo,
    today: datetime.date,
) -> tuple[DeadlineEvent | None, str, str | None]:
    """Convert one raw Vikunja task dict into a ``DeadlineEvent`` or skip reason.

    Returns ``(event, status, warning)`` where ``status`` is one of
    ``'ok'``, ``'done'``, ``'undated'``, or ``'invalid'``.
    """
    if bool(task.get("done")):
        return None, "done", None

    raw_due = task.get("due_date")
    try:
        due_date = parse_vikunja_due_date(raw_due, tz)
    except ValueError as exc:
        task_id = task.get("id")
        return None, "invalid", f"Skipped task id={task_id!r} with invalid due_date {raw_due!r}: {exc}"

    if due_date is None:
        return None, "undated", None

    raw_id = task.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        return None, "invalid", f"Skipped dated task with invalid id={raw_id!r}."

    raw_title = task.get("title")
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    if not title:
        return None, "invalid", f"Skipped task id={raw_id} with empty title."

    plain_desc = strip_html(task.get("description"))
    overdue_days = max(0, (today - due_date).days)
    if overdue_days > 0:
        event_date = today
        summary = f"!-{overdue_days}d {title}"
        origin_line = f"Termin: {due_date.isoformat()}"
        description = f"{origin_line}\n\n{plain_desc}" if plain_desc else origin_line
    else:
        event_date = due_date
        summary = title
        description = plain_desc

    return (
        DeadlineEvent(
            uid=f"{uid_prefix}task-{raw_id}",
            task_id=raw_id,
            summary=summary,
            description=description,
            event_date=event_date,
            due_date=due_date,
            overdue_days=overdue_days,
        ),
        "ok",
        None,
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


def render_ics(
    event: DeadlineEvent,
    reminders: Iterable[str],
    dtstamp: datetime.datetime | None = None,
) -> str:
    """Render an RFC 5545 VCALENDAR payload for a single all-day deadline event."""
    if dtstamp is None:
        dtstamp = datetime.datetime.now(datetime.timezone.utc)
    dtstamp_str = dtstamp.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    end_date = event.event_date + datetime.timedelta(days=1)

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//KonZi//Radicale Vikunja Sync 1.0//PL",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{event.uid}",
        f"DTSTAMP:{dtstamp_str}",
        f"DTSTART;VALUE=DATE:{event.event_date.strftime('%Y%m%d')}",
        f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}",
        f"SUMMARY:{escape_ics_text(event.summary)}",
    ]
    if event.description:
        lines.append(f"DESCRIPTION:{escape_ics_text(event.description)}")
    lines.extend(
        [
            "TRANSP:TRANSPARENT",
            "STATUS:CONFIRMED",
            "CLASS:PRIVATE",
            "CATEGORIES:Terminy",
            "X-KONZI-MANAGED:vikunja-sync",
            f"X-KONZI-SOURCE-TASK-ID:{event.task_id}",
        ]
    )

    for trigger in reminders:
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:{trigger}",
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

    is_managed = bool(uid) and uid.startswith(uid_prefix) and managed_marker == "vikunja-sync"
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
                raw_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp.read(), raw_headers
        except urllib.error.HTTPError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < len(retry_delays) and _is_retryable_transport_error(method, exc):
                sleeper(retry_delays[attempt])
                continue
            raise
    raise RuntimeError("unreachable retry loop termination")


class VikunjaSyncClient:
    """Minimal stdlib REST client for Vikunja and CalDAV client for Radicale."""

    def __init__(self, config: SyncConfig) -> None:
        self.config = config
        token = base64.b64encode(f"{config.username}:{config.password}".encode("utf-8")).decode("ascii")
        self._radicale_auth = f"Basic {token}"

    def _collection_url(self, collection_path: str) -> str:
        quoted = "/".join(urllib.parse.quote(seg, safe="") for seg in collection_path.strip("/").split("/"))
        return f"{self.config.base_url}/{quoted}/"

    def _resolve_href(self, href: str) -> str:
        return urllib.parse.urljoin(f"{self.config.base_url}/", href)

    def _vikunja_get_page(self, page: int) -> tuple[list[dict[str, object]], int | None]:
        query = urllib.parse.urlencode(
            {
                "filter": "done = false",
                "per_page": str(VIKUNJA_PER_PAGE),
                "page": str(page),
            }
        )
        url = f"{self.config.vikunja_base_url}/api/v1/tasks?{query}"
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {self.config.vikunja_api_token}",
                "Accept": "application/json",
                "User-Agent": "radicale-vikunja-sync/1.0",
            },
        )
        try:
            status, raw_bytes, raw_headers = _urlopen_with_retry(
                req,
                timeout=self.config.timeout,
                retry_delays=self.config.retry_delays,
            )
            if status < 200 or status >= 300:
                raise SyncError(f"GET {url} returned unexpected HTTP {status}")
            raw_body = raw_bytes.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            safe_detail = redact_secrets(
                detail[:300],
                api_token=self.config.vikunja_api_token,
                password=self.config.password,
            )
            raise SyncError(f"GET {url} failed with HTTP {exc.code}: {safe_detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_err = redact_secrets(
                str(exc),
                api_token=self.config.vikunja_api_token,
                password=self.config.password,
            )
            raise SyncError(f"GET {url} connection error: {safe_err}") from exc

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise SyncError(f"Invalid JSON from Vikunja API ({url}): {exc}") from exc

        if payload is None:
            tasks: list[dict[str, object]] = []
        elif isinstance(payload, list) and all(isinstance(item, dict) for item in payload):
            tasks = payload
        else:
            raise SyncError(f"Unexpected Vikunja API payload shape on page {page}: expected JSON array of task objects.")

        total_pages: int | None = None
        raw_total_pages = raw_headers.get("x-pagination-total-pages", "").strip()
        if raw_total_pages:
            try:
                total_pages = int(raw_total_pages)
            except ValueError as exc:
                raise SyncError(f"Invalid x-pagination-total-pages header {raw_total_pages!r}") from exc

        return tasks, total_pages

    def fetch_open_tasks(self) -> list[dict[str, object]]:
        all_tasks: list[dict[str, object]] = []
        page = 1
        while True:
            if page > MAX_VIKUNJA_PAGES:
                raise SyncError(f"Vikunja pagination exceeded safety cap of {MAX_VIKUNJA_PAGES} pages.")
            batch, total_pages = self._vikunja_get_page(page)
            all_tasks.extend(batch)
            if total_pages is not None:
                if total_pages > MAX_VIKUNJA_PAGES:
                    raise SyncError(
                        f"Vikunja reported {total_pages} pages (exceeds safety cap {MAX_VIKUNJA_PAGES})."
                    )
                if page >= total_pages:
                    break
            elif len(batch) < VIKUNJA_PER_PAGE:
                break
            page += 1
        return all_tasks

    def _caldav_request(
        self,
        method: str,
        url: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        req_headers = {
            "Authorization": self._radicale_auth,
            "User-Agent": "radicale-vikunja-sync/1.0",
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
            safe_detail = redact_secrets(
                detail[:300],
                api_token=self.config.vikunja_api_token,
                password=self.config.password,
            )
            raise SyncError(f"{method} {url} failed with HTTP {exc.code}: {safe_detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_err = redact_secrets(
                str(exc),
                api_token=self.config.vikunja_api_token,
                password=self.config.password,
            )
            raise SyncError(f"{method} {url} connection error: {safe_err}") from exc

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
    client: VikunjaSyncClient,
    config: SyncConfig,
    *,
    dry_run: bool = False,
    today: datetime.date | None = None,
    dtstamp: datetime.datetime | None = None,
) -> SyncStats:
    """Execute one fail-closed Vikunja -> Radicale CalDAV sync cycle."""
    stats = SyncStats(dry_run=dry_run)
    tz = ZoneInfo(config.default_tz)
    effective_today = today if today is not None else datetime.datetime.now(tz).date()

    # Phase 1: Read both sources completely before any write or delete.
    raw_tasks = client.fetch_open_tasks()
    existing_resources = client.fetch_events()

    stats.tasks_fetched = len(raw_tasks)
    stats.existing_total = len(existing_resources)

    desired_events: dict[str, DeadlineEvent] = {}
    for task in raw_tasks:
        event, status, warn = build_deadline_event(
            task,
            uid_prefix=config.uid_prefix,
            tz=tz,
            today=effective_today,
        )
        if warn:
            stats.warnings.append(warn)
        if status == "done":
            stats.tasks_skipped_done += 1
            continue
        if status == "undated":
            stats.tasks_skipped_undated += 1
            continue
        if status == "invalid" or event is None:
            stats.tasks_skipped_invalid += 1
            continue

        desired_events[event.uid] = event

    stats.events_desired = len(desired_events)
    stats.events_overdue = sum(1 for ev in desired_events.values() if ev.overdue_days > 0)

    existing_managed: dict[str, ExistingEvent] = {}
    for res in existing_resources:
        existing = inspect_existing_event(res, config.uid_prefix)
        if not existing.is_managed:
            stats.preserved_manual += 1
            continue
        stats.existing_managed += 1
        existing_managed[existing.uid] = existing

    # Phase 2: Reconcile creates, updates, and managed-only deletions.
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
    """Best-effort alert via homelab-notify (always redacts secrets)."""
    notify_path = Path(config.notify_bin)
    if not notify_path.is_file():
        return
    safe_msg = redact_secrets(
        message,
        api_token=config.vikunja_api_token,
        password=config.password,
    )[:500]
    try:
        subprocess.run(
            [
                str(notify_path),
                "-t",
                config.notify_topic,
                "-p",
                "high",
                "-T",
                "Radicale Vikunja sync failed",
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
        description="Sync open dated Vikunja tasks into an isolated Radicale CalDAV calendar."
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
    if env_arg is None and os.environ.get("RADICALE_VIKUNJA_SYNC_ENV", "").strip():
        env_arg = Path(os.environ["RADICALE_VIKUNJA_SYNC_ENV"].strip())

    config: SyncConfig | None = None
    try:
        config = load_config(env_arg, timeout=args.timeout)
        client = VikunjaSyncClient(config)
        stats = reconcile(client, config, dry_run=args.dry_run)
    except (SyncError, FileNotFoundError, OSError) as exc:
        safe_err = redact_secrets(
            str(exc),
            api_token=config.vikunja_api_token if config else "",
            password=config.password if config else "",
        )
        if args.notify_on_error and not args.dry_run and config is not None:
            notify_failure(config, safe_err)
        print(f"ERROR: {safe_err}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2))
    else:
        prefix = "[DRY-RUN] " if stats.dry_run else ""
        print(
            f"{prefix}fetched={stats.tasks_fetched} desired={stats.events_desired} "
            f"(overdue={stats.events_overdue}, undated={stats.tasks_skipped_undated}, "
            f"done={stats.tasks_skipped_done}, invalid={stats.tasks_skipped_invalid}) "
            f"created={stats.created} updated={stats.updated} unchanged={stats.unchanged} "
            f"deleted={stats.deleted} preserved_manual={stats.preserved_manual} "
            f"warnings={len(stats.warnings)}"
        )
        for warn in stats.warnings:
            print(f"WARN: {warn}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
