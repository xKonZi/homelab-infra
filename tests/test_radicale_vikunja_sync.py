"""Unit and mock-server integration tests for radicale-vikunja-sync.py."""

from __future__ import annotations

import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "ansible"
    / "roles"
    / "radicale"
    / "files"
    / "radicale-vikunja-sync.py"
)

_SPEC = importlib.util.spec_from_file_location("radicale_vikunja_sync", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
vsync = importlib.util.module_from_spec(_SPEC)
sys.modules["radicale_vikunja_sync"] = vsync
_SPEC.loader.exec_module(vsync)

WARSAW = ZoneInfo("Europe/Warsaw")


class ParseAndFormatTests(unittest.TestCase):
    def test_timezone_conversion_and_zero_dates(self) -> None:
        # 23:00Z in winter (CET +01:00) -> next day in Warsaw
        self.assertEqual(
            vsync.parse_vikunja_due_date("2026-12-20T23:00:00Z", WARSAW),
            datetime.date(2026, 12, 21),
        )
        # 22:00Z in summer (CEST +02:00) -> next day in Warsaw
        self.assertEqual(
            vsync.parse_vikunja_due_date("2026-07-10T22:00:00Z", WARSAW),
            datetime.date(2026, 7, 11),
        )
        # Plain ISO date and explicit offset
        self.assertEqual(
            vsync.parse_vikunja_due_date("2026-12-25", WARSAW),
            datetime.date(2026, 12, 25),
        )
        self.assertEqual(
            vsync.parse_vikunja_due_date("2026-12-21T00:00:00+01:00", WARSAW),
            datetime.date(2026, 12, 21),
        )
        # Unset / Vikunja zero dates -> None
        self.assertIsNone(vsync.parse_vikunja_due_date(None, WARSAW))
        self.assertIsNone(vsync.parse_vikunja_due_date("", WARSAW))
        self.assertIsNone(vsync.parse_vikunja_due_date("0001-01-01T00:00:00Z", WARSAW))
        self.assertIsNone(vsync.parse_vikunja_due_date("0001-01-01T00:00:00+00:00", WARSAW))

    def test_strip_html_description(self) -> None:
        html_input = (
            "<p>Sprawdzić indeks &amp; wpisać oceny.</p>"
            "<ul><li>Punkt 1<br>linia B</li><li>Punkt 2</li></ul>"
            "<script>alert(1)</script>"
        )
        self.assertEqual(
            vsync.strip_html(html_input),
            "Sprawdzić indeks & wpisać oceny.\n- Punkt 1\nlinia B\n- Punkt 2",
        )
        self.assertEqual(vsync.strip_html(""), "")
        self.assertEqual(vsync.strip_html(None), "")

    def test_build_deadline_event_overdue_and_ontime(self) -> None:
        today = datetime.date(2026, 12, 17)

        overdue_task = {
            "id": 12,
            "title": "Oddać sprawozdanie",
            "done": False,
            "due_date": "2026-12-14T23:00:00Z",  # 2026-12-15 in Warsaw -> -2d
            "description": "<p>Wysłać PDF na Moodle</p>",
        }
        ev_overdue, status, warn = vsync.build_deadline_event(
            overdue_task,
            uid_prefix="konzi-vikunja-sync-",
            tz=WARSAW,
            today=today,
        )
        self.assertEqual(status, "ok")
        self.assertIsNone(warn)
        assert ev_overdue is not None
        self.assertEqual(ev_overdue.uid, "konzi-vikunja-sync-task-12")
        self.assertEqual(ev_overdue.overdue_days, 2)
        self.assertEqual(ev_overdue.due_date, datetime.date(2026, 12, 15))
        self.assertEqual(ev_overdue.event_date, today)
        self.assertEqual(ev_overdue.summary, "!-2d Oddać sprawozdanie")
        self.assertEqual(ev_overdue.description, "Termin: 2026-12-15\n\nWysłać PDF na Moodle")

        ontime_task = {
            "id": 15,
            "title": "Projekt z baz danych",
            "done": False,
            "due_date": "2026-12-20T23:00:00Z",  # 2026-12-21 in Warsaw
            "description": "",
        }
        ev_ontime, status2, warn2 = vsync.build_deadline_event(
            ontime_task,
            uid_prefix="konzi-vikunja-sync-",
            tz=WARSAW,
            today=today,
        )
        self.assertEqual(status2, "ok")
        self.assertIsNone(warn2)
        assert ev_ontime is not None
        self.assertEqual(ev_ontime.overdue_days, 0)
        self.assertEqual(ev_ontime.event_date, datetime.date(2026, 12, 21))
        self.assertEqual(ev_ontime.summary, "Projekt z baz danych")
        self.assertEqual(ev_ontime.description, "")

    def test_reminders_default_off_and_configurable(self) -> None:
        self.assertEqual(vsync.parse_reminders(""), ())
        self.assertEqual(vsync.parse_reminders("  -P6DT6H , -PT6H "), ("-P6DT6H", "-PT6H"))
        with self.assertRaises(vsync.SyncError):
            vsync.parse_reminders("INVALID")
        with self.assertRaises(vsync.SyncError):
            vsync.parse_reminders("-P")

        event = vsync.DeadlineEvent(
            uid="konzi-vikunja-sync-task-7",
            task_id=7,
            summary="Olej do samochodu",
            description="",
            event_date=datetime.date(2026, 12, 17),
            due_date=datetime.date(2026, 12, 17),
            overdue_days=0,
        )
        dtstamp = datetime.datetime(2026, 12, 17, 9, 0, 0, tzinfo=datetime.timezone.utc)

        ics_silent = vsync.render_ics(event, (), dtstamp=dtstamp)
        self.assertNotIn("BEGIN:VALARM", ics_silent)
        self.assertIn("TRANSP:TRANSPARENT", ics_silent)
        self.assertIn("X-KONZI-MANAGED:vikunja-sync", ics_silent)

        ics_with_alarms = vsync.render_ics(event, ("-P6DT6H", "-PT6H"), dtstamp=dtstamp)
        self.assertEqual(ics_with_alarms.count("BEGIN:VALARM"), 2)
        self.assertIn("TRIGGER:-P6DT6H", ics_with_alarms)
        self.assertIn("TRIGGER:-PT6H", ics_with_alarms)

    def test_canonicalize_ics_immune_to_vobject_reordering(self) -> None:
        event = vsync.DeadlineEvent(
            uid="konzi-vikunja-sync-task-99",
            task_id=99,
            summary="!-3d Oddać dokumenty",
            description="Termin: 2026-12-14\n\nDłuższy opis z polskimi znakami ąćęłńóśźż",
            event_date=datetime.date(2026, 12, 17),
            due_date=datetime.date(2026, 12, 14),
            overdue_days=3,
        )
        dtstamp = datetime.datetime(2026, 12, 17, 9, 0, 0, tzinfo=datetime.timezone.utc)
        original = vsync.render_ics(event, ("-P6DT6H", "-PT6H"), dtstamp=dtstamp)

        # Simulate Radicale/vobject reordering of properties and VALARM blocks plus new DTSTAMP.
        reordered = (
            "BEGIN:VCALENDAR\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "PRODID:-//KonZi//Radicale Vikunja Sync 1.0//PL\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "CATEGORIES:Terminy\r\n"
            "CLASS:PRIVATE\r\n"
            "DESCRIPTION:Termin: 2026-12-14\\n\\nDłuższy opis z polskimi znakami ąćęłńóśźż\r\n"
            "DTEND;VALUE=DATE:20261218\r\n"
            "DTSTAMP:20990101T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261217\r\n"
            "STATUS:CONFIRMED\r\n"
            "SUMMARY:!-3d Oddać dokumenty\r\n"
            "TRANSP:TRANSPARENT\r\n"
            "UID:konzi-vikunja-sync-task-99\r\n"
            "X-KONZI-MANAGED:vikunja-sync\r\n"
            "X-KONZI-SOURCE-TASK-ID:99\r\n"
            "BEGIN:VALARM\r\n"
            "DESCRIPTION:!-3d Oddać dokumenty\r\n"
            "TRIGGER:-PT6H\r\n"
            "ACTION:DISPLAY\r\n"
            "END:VALARM\r\n"
            "BEGIN:VALARM\r\n"
            "TRIGGER:-P6DT6H\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:!-3d Oddać dokumenty\r\n"
            "END:VALARM\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.assertEqual(vsync.canonicalize_ics(original), vsync.canonicalize_ics(reordered))


class _MockServerState:
    def __init__(self) -> None:
        self.vikunja_pages: dict[int, list[dict[str, Any]] | None] = {1: []}
        self.vikunja_total_pages: int = 1
        self.vikunja_status: int = 200
        self.vikunja_raw_override: bytes | None = None
        self.caldav_events: dict[str, tuple[str, str]] = {}
        self.caldav_requests: list[tuple[str, str]] = []
        self.etag_seq: int = 1

    def next_etag(self) -> str:
        self.etag_seq += 1
        return f'"etag-{self.etag_seq}"'


def _make_handler(state: _MockServerState, expected_token: str) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/v1/tasks":
                self._send(404, b"not found", "text/plain")
                return
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {expected_token}":
                self._send(401, f"bad token {auth}".encode(), "text/plain")
                return
            if state.vikunja_status != 200:
                self._send(state.vikunja_status, b"upstream error", "text/plain")
                return
            if state.vikunja_raw_override is not None:
                self._send(200, state.vikunja_raw_override, "application/json")
                return
            qs = parse_qs(parsed.query)
            page = int(qs.get("page", ["1"])[0])
            payload = state.vikunja_pages.get(page, [])
            body = json.dumps(payload).encode("utf-8")
            self._send(
                200,
                body,
                "application/json",
                {"x-pagination-total-pages": str(state.vikunja_total_pages)},
            )

        def do_REPORT(self) -> None:  # noqa: N802
            state.caldav_requests.append(("REPORT", self.path))
            _ = self._read_body()
            items = []
            for href, (etag, ics_text) in sorted(state.caldav_events.items()):
                items.append(
                    "<D:response>"
                    f"<D:href>{escape(href)}</D:href>"
                    "<D:propstat>"
                    f"<D:prop><D:getetag>{escape(etag)}</D:getetag>"
                    f'<C:calendar-data xmlns:C="urn:ietf:params:xml:ns:caldav">{escape(ics_text)}</C:calendar-data>'
                    "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
                    "</D:response>"
                )
            xml_body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:">'
                + "".join(items)
                + "</D:multistatus>"
            ).encode("utf-8")
            self._send(207, xml_body, "application/xml; charset=utf-8")

        def do_PUT(self) -> None:  # noqa: N802
            state.caldav_requests.append(("PUT", self.path))
            href = unquote(self.path)
            body = self._read_body().decode("utf-8")
            if self.headers.get("If-None-Match") == "*" and href in state.caldav_events:
                self._send(412, b"Precondition Failed", "text/plain")
                return
            if_match = self.headers.get("If-Match")
            if if_match and href in state.caldav_events and state.caldav_events[href][0] != if_match:
                self._send(412, b"ETag mismatch", "text/plain")
                return
            is_new = href not in state.caldav_events
            state.caldav_events[href] = (state.next_etag(), body)
            self._send(201 if is_new else 204, b"", "text/plain")

        def do_DELETE(self) -> None:  # noqa: N802
            state.caldav_requests.append(("DELETE", self.path))
            href = unquote(self.path)
            if href not in state.caldav_events:
                self._send(404, b"Not Found", "text/plain")
                return
            if_match = self.headers.get("If-Match")
            if if_match and state.caldav_events[href][0] != if_match:
                self._send(412, b"ETag mismatch", "text/plain")
                return
            del state.caldav_events[href]
            self._send(204, b"", "text/plain")

    return Handler


class MockServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "tk_super_secret_readonly_token"
        self.state = _MockServerState()
        # Pre-seed a manual timed exam in Terminy that must NEVER be touched.
        self.manual_href = "/konzi/7b519db8-5e3a-efed-b930-4e40dceb3a53/manual-exam-1.ics"
        self.manual_ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:manual-exam-1\r\n"
            "DTSTART;TZID=Europe/Warsaw:20261222T100000\r\n"
            "DTEND;TZID=Europe/Warsaw:20261222T113000\r\n"
            "SUMMARY:Kolokwium Bazy danych\r\n"
            "TRANSP:OPAQUE\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.state.caldav_events[self.manual_href] = ('"manual-etag"', self.manual_ics)

        handler_cls = _make_handler(self.state, self.token)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

        self.config = vsync.SyncConfig(
            base_url=self.base_url,
            username="radicale-sync",
            password="sync-secret-password",
            vikunja_base_url=self.base_url,
            vikunja_api_token=self.token,
            target_collection="konzi/7b519db8-5e3a-efed-b930-4e40dceb3a53",
            uid_prefix="konzi-vikunja-sync-",
            reminders=(),
            default_tz="Europe/Warsaw",
            notify_bin="/nonexistent/notify",
            notify_topic="alerts",
            timeout=5.0,
        )
        self.client = vsync.VikunjaSyncClient(self.config)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_end_to_end_pagination_preserve_manual_rollover_and_empty_cleanup(self) -> None:
        self.state.vikunja_total_pages = 2
        self.state.vikunja_pages = {
            1: [
                {
                    "id": 1,
                    "title": "Oddać sprawozdanie",
                    "done": False,
                    "due_date": "2026-12-14T23:00:00Z",  # 2026-12-15 -> -2d
                    "description": "<p>PDF na Moodle</p>",
                },
                {
                    "id": 2,
                    "title": "PGE — brak faktury",
                    "done": False,
                    "due_date": "0001-01-01T00:00:00Z",  # undated tail
                    "description": "",
                },
            ],
            2: [
                {
                    "id": 3,
                    "title": "Olej do samochodu",
                    "done": False,
                    "due_date": "2026-12-17",
                    "description": "",
                },
                {
                    "id": 4,
                    "title": "Zamknięte zadanie",
                    "done": True,
                    "due_date": "2026-12-18",
                    "description": "",
                },
            ],
        }

        day1 = datetime.date(2026, 12, 17)
        stats1 = vsync.reconcile(self.client, self.config, today=day1)
        self.assertEqual(stats1.tasks_fetched, 4)
        self.assertEqual(stats1.events_desired, 2)
        self.assertEqual(stats1.events_overdue, 1)
        self.assertEqual(stats1.tasks_skipped_undated, 1)
        self.assertEqual(stats1.tasks_skipped_done, 1)
        self.assertEqual(stats1.created, 2)
        self.assertEqual(stats1.preserved_manual, 1)
        self.assertIn(self.manual_href, self.state.caldav_events)

        # Second run same day -> pure idempotency (0 PUT, 0 DELETE)
        self.state.caldav_requests.clear()
        stats2 = vsync.reconcile(self.client, self.config, today=day1)
        self.assertEqual(stats2.unchanged, 2)
        self.assertEqual(stats2.created, 0)
        self.assertEqual(stats2.updated, 0)
        self.assertEqual(stats2.deleted, 0)
        self.assertEqual([m for m, _ in self.state.caldav_requests], ["REPORT"])

        # Next day rollover -> task 1 becomes -3d, task 3 becomes -1d -> 2 updates
        day2 = datetime.date(2026, 12, 18)
        stats3 = vsync.reconcile(self.client, self.config, today=day2)
        self.assertEqual(stats3.events_overdue, 2)
        self.assertEqual(stats3.updated, 2)
        self.assertEqual(stats3.deleted, 0)
        task1_ics = self.state.caldav_events[
            "/konzi/7b519db8-5e3a-efed-b930-4e40dceb3a53/konzi-vikunja-sync-task-1.ics"
        ][1]
        self.assertIn("SUMMARY:!-3d Oddać sprawozdanie", task1_ics)
        self.assertIn("DTSTART;VALUE=DATE:20261218", task1_ics)

        # All tasks done / empty valid response [] -> deletes both managed events, preserves manual exam
        self.state.vikunja_total_pages = 0
        self.state.vikunja_pages = {1: []}
        stats4 = vsync.reconcile(self.client, self.config, today=day2)
        self.assertEqual(stats4.events_desired, 0)
        self.assertEqual(stats4.deleted, 2)
        self.assertEqual(stats4.preserved_manual, 1)
        self.assertEqual(list(self.state.caldav_events.keys()), [self.manual_href])

        # Re-create 1 task then test JSON null response also cleans up safely
        self.state.vikunja_total_pages = 1
        self.state.vikunja_pages = {
            1: [{"id": 5, "title": "Czesne", "done": False, "due_date": "2026-12-20", "description": ""}]
        }
        stats5 = vsync.reconcile(self.client, self.config, today=day2)
        self.assertEqual(stats5.created, 1)

        self.state.vikunja_total_pages = 0
        self.state.vikunja_pages = {1: None}
        stats6 = vsync.reconcile(self.client, self.config, today=day2)
        self.assertEqual(stats6.deleted, 1)
        self.assertEqual(list(self.state.caldav_events.keys()), [self.manual_href])

    def test_fail_closed_on_vikunja_errors_and_secret_redaction(self) -> None:
        # Seed one managed event first.
        self.state.vikunja_total_pages = 1
        self.state.vikunja_pages = {
            1: [{"id": 10, "title": "Rachunek", "done": False, "due_date": "2026-12-20", "description": ""}]
        }
        vsync.reconcile(self.client, self.config, today=datetime.date(2026, 12, 17))
        before_snapshot = dict(self.state.caldav_events)

        # Case 1: Vikunja returns HTTP 500 -> zero CalDAV mutations.
        self.state.vikunja_status = 500
        self.state.caldav_requests.clear()
        with self.assertRaises(vsync.SyncError):
            vsync.reconcile(self.client, self.config, today=datetime.date(2026, 12, 17))
        self.assertEqual(self.state.caldav_requests, [])
        self.assertEqual(self.state.caldav_events, before_snapshot)

        # Case 2: Invalid JSON -> zero CalDAV mutations.
        self.state.vikunja_status = 200
        self.state.vikunja_raw_override = b"{not-json"
        with self.assertRaises(vsync.SyncError):
            vsync.reconcile(self.client, self.config, today=datetime.date(2026, 12, 17))
        self.assertEqual(self.state.caldav_events, before_snapshot)

        # Case 3: HTTP 401 via CLI main() -> exit code 1 and token redacted from stderr.
        self.state.vikunja_raw_override = None
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / "env"
            env_path.write_text(
                "\n".join(
                    [
                        f"RADICALE_BASE_URL={self.base_url}",
                        "RADICALE_SYNC_USER=radicale-sync",
                        "RADICALE_SYNC_PASSWORD=sync-secret-password",
                        f"RADICALE_VIKUNJA_BASE_URL={self.base_url}",
                        "RADICALE_VIKUNJA_API_TOKEN=wrong-secret-leak-check",
                        "RADICALE_VIKUNJA_TARGET_COLLECTION=konzi/7b519db8-5e3a-efed-b930-4e40dceb3a53",
                    ]
                ),
                encoding="utf-8",
            )
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = vsync.main(["--env-file", str(env_path)])
            self.assertEqual(rc, 1)
            err_out = stderr_buf.getvalue()
            self.assertIn("ERROR:", err_out)
            self.assertNotIn("wrong-secret-leak-check", err_out)
            self.assertIn("<VIKUNJA_API_TOKEN>", err_out)


class TransportRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = vsync.SyncConfig(
            base_url="https://cal.home.konzi.dev",
            username="radicale-sync",
            password="sync-secret-password",
            vikunja_base_url="https://tasks.home.konzi.dev",
            vikunja_api_token="tk_secret_retry_token",
            target_collection="konzi/7b519db8-5e3a-efed-b930-4e40dceb3a53",
            uid_prefix="konzi-vikunja-sync-",
            reminders=(),
            default_tz="Europe/Warsaw",
            notify_bin="/nonexistent/notify",
            notify_topic="alerts",
            timeout=5.0,
        )
        self.client = vsync.VikunjaSyncClient(self.config)

    @staticmethod
    def _mock_response(status: int, body: bytes, headers: dict[str, str] | None = None) -> mock.MagicMock:
        resp = mock.MagicMock()
        resp.status = status
        resp.headers = headers or {}
        resp.read.return_value = body
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_transient_dns_error_recovers_on_third_attempt(self) -> None:
        dns_err = urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
        ok_resp = self._mock_response(200, b"[]", {"X-Pagination-Total-Pages": "1"})
        with (
            mock.patch.object(vsync.urllib.request, "urlopen", side_effect=[dns_err, dns_err, ok_resp]) as m_open,
            mock.patch.object(vsync.time, "sleep") as m_sleep,
        ):
            tasks = self.client.fetch_open_tasks()
        self.assertEqual(tasks, [])
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])

    def test_persistent_dns_error_fails_closed_with_secret_redaction(self) -> None:
        dns_err = urllib.error.URLError(
            socket.gaierror(-3, f"failed with {self.config.vikunja_api_token} and {self.config.password}")
        )
        with (
            mock.patch.object(vsync.urllib.request, "urlopen", side_effect=[dns_err, dns_err, dns_err]) as m_open,
            mock.patch.object(vsync.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(vsync.SyncError) as ctx:
                self.client.fetch_open_tasks()
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])
        msg = str(ctx.exception)
        self.assertNotIn(self.config.vikunja_api_token, msg)
        self.assertNotIn(self.config.password, msg)
        self.assertIn("<VIKUNJA_API_TOKEN>", msg)
        self.assertIn("<RADICALE_SYNC_PASSWORD>", msg)

    def test_http_error_is_never_retried(self) -> None:
        http_err = urllib.error.HTTPError(
            url="https://tasks.home.konzi.dev/api/v1/tasks",
            code=500,
            msg="Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"server boom"),
        )
        with (
            mock.patch.object(vsync.urllib.request, "urlopen", side_effect=http_err) as m_open,
            mock.patch.object(vsync.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(vsync.SyncError):
                self.client.fetch_open_tasks()
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()

    def test_put_retries_preconnect_dns_but_not_postconnect_timeout(self) -> None:
        dns_err = urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
        ok_resp = self._mock_response(201, b"")
        with (
            mock.patch.object(vsync.urllib.request, "urlopen", side_effect=[dns_err, ok_resp]) as m_open,
            mock.patch.object(vsync.time, "sleep") as m_sleep,
        ):
            self.client.put_event("konzi-vikunja-sync-task-1", "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", create=True)
        self.assertEqual(m_open.call_count, 2)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0])

        with (
            mock.patch.object(vsync.urllib.request, "urlopen", side_effect=TimeoutError("timed out")) as m_open,
            mock.patch.object(vsync.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(vsync.SyncError):
                self.client.put_event(
                    "konzi-vikunja-sync-task-2", "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", create=True
                )
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
