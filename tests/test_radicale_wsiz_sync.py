"""Unit and mock-server integration tests for radicale-wsiz-sync.py."""

from __future__ import annotations

import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import unquote
from xml.sax.saxutils import escape

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "ansible"
    / "roles"
    / "radicale"
    / "files"
    / "radicale-wsiz-sync.py"
)

_SPEC = importlib.util.spec_from_file_location("radicale_wsiz_sync", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
wsiz = importlib.util.module_from_spec(_SPEC)
sys.modules["radicale_wsiz_sync"] = wsiz
_SPEC.loader.exec_module(wsiz)


SAMPLE_OUTLOOK_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "METHOD:PUBLISH\r\n"
    "PRODID:Microsoft Exchange Server 2010\r\n"
    "VERSION:2.0\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:040000008200E00074C5B7101A82E00800000000EE33080C52A6DC01000000000000000\r\n"
    " 0100000009ABFF27CBF244A4EA2507FEDBB83754E\r\n"
    "SUMMARY:IN.INP.025 A W1 2026 L Algorytmy i struktury danych\r\n"
    "DTSTART;TZID=Central European Standard Time:20260313T181000\r\n"
    "DTEND;TZID=Central European Standard Time:20260313T204500\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:https://wsiz.webex.com/wsiz/j.php?MTID=m803f375e6a00aa6ede1df9020c\r\n"
    " 40bfad\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:ask-webex-oct\r\n"
    "SUMMARY:IN.INP.010 A W1 2026 Z Architektura systemów komputerowych\r\n"
    "DTSTART;TZID=Central European Standard Time:20261016T162000\r\n"
    "DTEND;TZID=Central European Standard Time:20261016T180000\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:https://wsiz.webex.com/wsiz-en/j.php?MTID=m41e907f9f9567822007e227\r\n"
    " ad9451cc1\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:ask-lab-onsite\r\n"
    "SUMMARY:IN.INP.010 A L4 2026 Z Architektura systemów komputerowych\r\n"
    "DTSTART;TZID=Central European Standard Time:20261017T080000\r\n"
    "DTEND;TZID=Central European Standard Time:20261017T094000\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:RZ RA145b\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:ang-lk3\r\n"
    "SUMMARY:JA.1NP.PA2.002 A LK3 2026 Z Język angielski cz.2 - poziom A2\r\n"
    "DTSTART;TZID=Central European Standard Time:20261017T095000\r\n"
    "DTEND;TZID=Central European Standard Time:20261017T113000\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:RZ RA237\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:soc-l1\r\n"
    "SUMMARY:IN.INP.CYB.003 A L1 2026 Z Podstawy operacji bezpieczeństwa (SOC)\r\n"
    "DTSTART;TZID=Central European Standard Time:20261018T080000\r\n"
    "DTEND;TZID=Central European Standard Time:20261018T094000\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:RZ RA22\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:po-nov-cet\r\n"
    "SUMMARY:IN.INP.008 A W1 2026 Z Programowanie obiektowe\r\n"
    "DTSTART;TZID=Central European Standard Time:20261106T162000\r\n"
    "DTEND;TZID=Central European Standard Time:20261106T180000\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:https://wsiz.webex.com/wsiz/j.php?MTID=mfb3b7be7a410b9498ef245f4d7\r\n"
    " db1a43\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:ask-aula-nov\r\n"
    "SUMMARY:IN.INP.010 A W1 2026 Z Architektura systemów komputerowych\r\n"
    "DTSTART;TZID=Central European Standard Time:20261107T114500\r\n"
    "DTEND;TZID=Central European Standard Time:20261107T132500\r\n"
    "TRANSP:OPAQUE\r\n"
    "STATUS:CONFIRMED\r\n"
    "LOCATION:RZ RAAula\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:cancelled-item\r\n"
    "SUMMARY:IN.INP.010 A W1 2026 Z Odwołany wykład\r\n"
    "DTSTART;TZID=Central European Standard Time:20261108T080000\r\n"
    "DTEND;TZID=Central European Standard Time:20261108T094000\r\n"
    "STATUS:CANCELLED\r\n"
    "LOCATION:RZ RAAula\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:plain-meeting\r\n"
    "SUMMARY:Spotkanie z promotorem\r\n"
    "DTSTART;TZID=Central European Standard Time:20261110T170000\r\n"
    "DTEND;TZID=Central European Standard Time:20261110T173000\r\n"
    "LOCATION:RZ RA101\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


class WsizParserAndFormattingTests(unittest.TestCase):
    """Test Outlook ICS parsing, Windows TZID DST conversion, and WSIiZ formatting."""

    def setUp(self) -> None:
        self.cfg = wsiz.SyncConfig(
            base_url="https://cal.home.konzi.dev",
            username="radicale-sync",
            password="secret",
            ics_url="https://outlook.office365.com/owa/calendar/SECRET_TOKEN/calendar.ics",
            target_collection="konzi/a2cc0870-ed07-ce73-c846-7b1c90260725",
            uid_prefix="konzi-wsiz-sync-",
            online_reminder="-PT15M",
            default_tz="Europe/Warsaw",
            notify_bin="/usr/local/bin/homelab-notify",
            notify_topic="alerts",
        )

    def test_parses_real_wsiz_patterns_dst_and_online_vs_onsite(self) -> None:
        raw_events = wsiz.parse_outlook_ics(SAMPLE_OUTLOOK_ICS)
        self.assertEqual(len(raw_events), 9)

        warnings: list[str] = []
        formatted_by_src: dict[str, tuple[wsiz.NormalizedEvent, bool]] = {}
        for raw in raw_events:
            ev, matched = wsiz.format_wsiz_event(raw, self.cfg, warnings)
            if ev is not None:
                formatted_by_src[ev.source_uid] = (ev, matched)

        self.assertEqual(warnings, [])
        self.assertNotIn("cancelled-item", formatted_by_src)
        self.assertEqual(len(formatted_by_src), 8)

        # 1. March 13 (CET = UTC+1): 18:10 -> 17:10Z, Webex online
        alg_uid = "040000008200E00074C5B7101A82E00800000000EE33080C52A6DC010000000000000000100000009ABFF27CBF244A4EA2507FEDBB83754E"
        alg, alg_matched = formatted_by_src[alg_uid]
        self.assertTrue(alg_matched)
        self.assertEqual(alg.summary, "💻 [W] Algorytmy i struktury danych")
        self.assertEqual(alg.location, "Online (Webex)")
        self.assertTrue(alg.is_online)
        self.assertEqual(alg.reminder, "-PT15M")
        self.assertIn("https://wsiz.webex.com/wsiz/j.php?MTID=", alg.url or "")
        self.assertEqual(alg.start_dt, datetime.datetime(2026, 3, 13, 17, 10, tzinfo=datetime.timezone.utc))
        self.assertEqual(alg.end_dt, datetime.datetime(2026, 3, 13, 19, 45, tzinfo=datetime.timezone.utc))

        alg_ics = wsiz.render_ics(alg)
        self.assertIn("DTSTART:20260313T171000Z\r\n", alg_ics)
        self.assertIn("BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\n", alg_ics)
        self.assertIn("X-KONZI-MANAGED:wsiz-ics-sync\r\n", alg_ics)

        # 2. October 16 (CEST = UTC+2): 16:20 -> 14:20Z, Webex wsiz-en online
        ask_oct, _ = formatted_by_src["ask-webex-oct"]
        self.assertEqual(ask_oct.summary, "💻 [W] Architektura systemów komputerowych")
        self.assertEqual(ask_oct.location, "Online (Webex)")
        self.assertEqual(ask_oct.start_dt, datetime.datetime(2026, 10, 16, 14, 20, tzinfo=datetime.timezone.utc))

        # 3. November 6 (CET = UTC+1): 16:20 -> 15:20Z
        po_nov, _ = formatted_by_src["po-nov-cet"]
        self.assertEqual(po_nov.start_dt, datetime.datetime(2026, 11, 6, 15, 20, tzinfo=datetime.timezone.utc))

        # 4. On-site events keep raw LOCATION 1:1 (including RZ prefix) and have ZERO VALARM
        lab, lab_matched = formatted_by_src["ask-lab-onsite"]
        self.assertTrue(lab_matched)
        self.assertFalse(lab.is_online)
        self.assertEqual(lab.summary, "[L] Architektura systemów komputerowych")
        self.assertEqual(lab.location, "RZ RA145b")
        self.assertIsNone(lab.reminder)
        self.assertIsNone(lab.url)
        lab_ics = wsiz.render_ics(lab)
        self.assertNotIn("BEGIN:VALARM", lab_ics)
        self.assertIn("LOCATION:RZ RA145b\r\n", lab_ics)

        ang, _ = formatted_by_src["ang-lk3"]
        self.assertEqual(ang.summary, "[LK] Język angielski cz.2 - poziom A2")
        self.assertEqual(ang.location, "RZ RA237")

        soc, _ = formatted_by_src["soc-l1"]
        self.assertEqual(soc.summary, "[L] Podstawy operacji bezpieczeństwa (SOC)")

        aula, _ = formatted_by_src["ask-aula-nov"]
        self.assertEqual(aula.summary, "[W] Architektura systemów komputerowych")
        self.assertEqual(aula.location, "RZ RAAula")

        # 5. Non-WSIiZ fallback preserves original title
        plain, plain_matched = formatted_by_src["plain-meeting"]
        self.assertFalse(plain_matched)
        self.assertEqual(plain.summary, "Spotkanie z promotorem")
        self.assertEqual(plain.location, "RZ RA101")

    def test_recurring_event_preserves_iana_tzid_and_emits_vtimezone(self) -> None:
        ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:rec-1\r\n"
            "SUMMARY:IN.INP.010 A W1 2026 Z Architektura systemów komputerowych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261017T114500\r\n"
            "DTEND;TZID=Central European Standard Time:20261017T132500\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=4\r\n"
            "LOCATION:RZ RAAula\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        raw = wsiz.parse_outlook_ics(ics)[0]
        warnings: list[str] = []
        ev, _ = wsiz.format_wsiz_event(raw, self.cfg, warnings)
        assert ev is not None
        rendered = wsiz.render_ics(ev)
        self.assertIn("BEGIN:VTIMEZONE\r\nTZID:Europe/Warsaw\r\n", rendered)
        self.assertIn("DTSTART;TZID=Europe/Warsaw:20261017T114500\r\n", rendered)
        self.assertIn("RRULE:FREQ=WEEKLY;COUNT=4\r\n", rendered)
        for phys in rendered.split("\r\n"):
            if phys:
                self.assertLessEqual(len(phys.encode("utf-8")), 75)

    def test_redact_secret_masks_ics_url(self) -> None:
        raw_err = f"Connection failed for {self.cfg.ics_url} timeout"
        masked = wsiz.redact_secret(raw_err, self.cfg.ics_url)
        self.assertNotIn("SECRET_TOKEN", masked)
        self.assertIn("<WSIZ_ICS_URL>", masked)

    def test_canonicalize_ics_ignores_radicale_vobject_reordering(self) -> None:
        online_event = wsiz.NormalizedEvent(
            uid="konzi-wsiz-sync-online-1",
            source_uid="orig-online",
            summary="💻 [W] Matematyka, część 1",
            location="Online (Webex)",
            description="Tryb: Online (Webex)\nLink: https://wsiz.webex.com/wsiz/j.php?MTID=abc",
            url="https://wsiz.webex.com/wsiz/j.php?MTID=abc",
            is_online=True,
            is_all_day=False,
            is_recurring=False,
            start_date=None,
            end_date=None,
            start_dt=datetime.datetime(2026, 4, 17, 16, 10, tzinfo=datetime.timezone.utc),
            end_dt=datetime.datetime(2026, 4, 17, 18, 45, tzinfo=datetime.timezone.utc),
            tzid=None,
            rrule="",
            transp="OPAQUE",
            reminder="-PT15M",
        )
        online_rendered = wsiz.render_ics(
            online_event,
            dtstamp=datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc),
        )
        online_radicale = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "PRODID:-//KonZi//Radicale WSIiZ Sync 1.0//PL\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:konzi-wsiz-sync-online-1\r\n"
            "DTSTART:20260417T161000Z\r\n"
            "DTEND:20260417T184500Z\r\n"
            "CATEGORIES:Studia\r\n"
            "CLASS:PRIVATE\r\n"
            "DESCRIPTION:Tryb: Online (Webex)\\nLink: https://wsiz.webex.com/wsiz/j.php?M\r\n"
            " TID=abc\r\n"
            "DTSTAMP:20261216T180000Z\r\n"
            "LOCATION:Online (Webex)\r\n"
            "STATUS:CONFIRMED\r\n"
            "SUMMARY:💻 [W] Matematyka\\, część 1\r\n"
            "TRANSP:OPAQUE\r\n"
            "URL:https://wsiz.webex.com/wsiz/j.php?MTID=abc\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:💻 [W] Matematyka\\, część 1\r\n"
            "TRIGGER:-PT15M\r\n"
            "END:VALARM\r\n"
            "X-KONZI-MANAGED:wsiz-ics-sync\r\n"
            "X-KONZI-SOURCE-UID:orig-online\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.assertEqual(wsiz.canonicalize_ics(online_rendered), wsiz.canonicalize_ics(online_radicale))
        self.assertNotEqual(
            wsiz.canonicalize_ics(online_rendered),
            wsiz.canonicalize_ics(online_radicale.replace("TRIGGER:-PT15M", "TRIGGER:-PT30M")),
        )

        rec_event = wsiz.NormalizedEvent(
            uid="konzi-wsiz-sync-rec-1",
            source_uid="orig-rec",
            summary="[L] Sieci",
            location="RZ RA22",
            description="Tryb: Stacjonarne",
            url=None,
            is_online=False,
            is_all_day=False,
            is_recurring=True,
            start_date=None,
            end_date=None,
            start_dt=datetime.datetime(2026, 4, 17, 10, 0),
            end_dt=datetime.datetime(2026, 4, 17, 11, 30),
            tzid="Europe/Warsaw",
            rrule="FREQ=WEEKLY;COUNT=5",
            transp="OPAQUE",
            reminder=None,
        )
        rec_rendered = wsiz.render_ics(
            rec_event,
            dtstamp=datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc),
        )
        rec_radicale = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "PRODID:-//KonZi//Radicale WSIiZ Sync 1.0//PL\r\n"
            "BEGIN:VTIMEZONE\r\n"
            "TZID:Europe/Warsaw\r\n"
            "BEGIN:STANDARD\r\n"
            "DTSTART:19701025T030000\r\n"
            "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
            "TZNAME:CET\r\n"
            "TZOFFSETFROM:+0200\r\n"
            "TZOFFSETTO:+0100\r\n"
            "END:STANDARD\r\n"
            "BEGIN:DAYLIGHT\r\n"
            "DTSTART:19700329T020000\r\n"
            "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
            "TZNAME:CEST\r\n"
            "TZOFFSETFROM:+0100\r\n"
            "TZOFFSETTO:+0200\r\n"
            "END:DAYLIGHT\r\n"
            "X-LIC-LOCATION:Europe/Warsaw\r\n"
            "END:VTIMEZONE\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:konzi-wsiz-sync-rec-1\r\n"
            "DTSTART;TZID=Europe/Warsaw:20260417T100000\r\n"
            "DTEND;TZID=Europe/Warsaw:20260417T113000\r\n"
            "CATEGORIES:Studia\r\n"
            "CLASS:PRIVATE\r\n"
            "DESCRIPTION:Tryb: Stacjonarne\r\n"
            "DTSTAMP:20261216T180000Z\r\n"
            "LOCATION:RZ RA22\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=5\r\n"
            "STATUS:CONFIRMED\r\n"
            "SUMMARY:[L] Sieci\r\n"
            "TRANSP:OPAQUE\r\n"
            "X-KONZI-MANAGED:wsiz-ics-sync\r\n"
            "X-KONZI-SOURCE-UID:orig-rec\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.assertEqual(wsiz.canonicalize_ics(rec_rendered), wsiz.canonicalize_ics(rec_radicale))
        self.assertNotEqual(
            wsiz.canonicalize_ics(rec_rendered),
            wsiz.canonicalize_ics(rec_radicale.replace("LOCATION:RZ RA22", "LOCATION:RZ RA101")),
        )


class _MockServerState:
    def __init__(self) -> None:
        self.ics_payload: str = ""
        self.ics_status: int = 200
        self.events: dict[str, tuple[str, str]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.etag_counter: int = 1

    def next_etag(self) -> str:
        self.etag_counter += 1
        return f'"etag-{self.etag_counter}"'


def _make_handler(state: _MockServerState):
    class MockHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            state.requests.append(("GET", self.path, {}))
            if self.path == "/secret-feed/plan.ics":
                if state.ics_status != 200:
                    self.send_response(state.ics_status)
                    self.end_headers()
                    self.wfile.write(b"feed error")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/calendar; charset=utf-8")
                self.end_headers()
                self.wfile.write(state.ics_payload.encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_REPORT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            path = unquote(self.path)
            state.requests.append(("REPORT", path, dict(self.headers)))
            if path != "/konzi/studia-wsiz/":
                self.send_response(404)
                self.end_headers()
                return
            responses = []
            for href, (etag, body) in sorted(state.events.items()):
                responses.append(
                    f"<D:response><D:href>{escape(href)}</D:href>"
                    f"<D:propstat><D:prop><D:getetag>{escape(etag)}</D:getetag>"
                    f"<C:calendar-data>{escape(body)}</C:calendar-data></D:prop>"
                    f"<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                )
            xml_body = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
                + "".join(responses)
                + "</D:multistatus>"
            ).encode("utf-8")
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.end_headers()
            self.wfile.write(xml_body)

        def do_PUT(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            path = unquote(self.path)
            headers = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(("PUT", path, headers))
            if headers.get("if-none-match") == "*" and path in state.events:
                self.send_response(412)
                self.end_headers()
                return
            if "if-match" in headers:
                cur = state.events.get(path)
                if cur is None or cur[0] != headers["if-match"]:
                    self.send_response(412)
                    self.end_headers()
                    return
            existed = path in state.events
            state.events[path] = (state.next_etag(), body)
            self.send_response(204 if existed else 201)
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            path = unquote(self.path)
            headers = {k.lower(): v for k, v in self.headers.items()}
            state.requests.append(("DELETE", path, headers))
            if path not in state.events:
                self.send_response(404)
                self.end_headers()
                return
            if "if-match" in headers and state.events[path][0] != headers["if-match"]:
                self.send_response(412)
                self.end_headers()
                return
            del state.events[path]
            self.send_response(204)
            self.end_headers()

    return MockHandler


class WsizMockIntegrationTests(unittest.TestCase):
    """End-to-end mock HTTP server tests for Outlook ICS -> Radicale reconciliation."""

    def setUp(self) -> None:
        self.state = _MockServerState()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.tmp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.tmp_dir.name) / "wsiz.env"
        self.secret_url = f"http://127.0.0.1:{self.port}/secret-feed/plan.ics"
        self.env_path.write_text(
            f'RADICALE_BASE_URL="http://127.0.0.1:{self.port}"\n'
            'RADICALE_SYNC_USER="radicale-sync"\n'
            'RADICALE_SYNC_PASSWORD="test-secret-password"\n'
            f'RADICALE_WSIZ_ICS_URL="{self.secret_url}"\n'
            'RADICALE_WSIZ_TARGET_COLLECTION="konzi/studia-wsiz"\n'
            'RADICALE_WSIZ_UID_PREFIX="konzi-wsiz-sync-"\n'
            'RADICALE_WSIZ_ONLINE_REMINDER="-PT15M"\n',
            encoding="utf-8",
        )
        self._saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("RADICALE_")}

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp_dir.cleanup()
        os.environ.update(self._saved_env)

    def _run_cli(self, *extra: str) -> tuple[int, dict[str, Any], str]:
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            rc = wsiz.main(["--env-file", str(self.env_path), "--json", *extra])
        data = json.loads(stdout_buf.getvalue()) if stdout_buf.getvalue().strip() else {}
        return rc, data, stderr_buf.getvalue()

    def test_lifecycle_create_idempotent_update_delete_and_preserve_manual(self) -> None:
        manual_exam = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:manual-exam-1\r\nSUMMARY:EGZAMIN: Algorytmy\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        spoofed_prefix = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:konzi-wsiz-sync-manual-lookalike\r\nSUMMARY:Ręczny wpis\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        self.state.events["/konzi/studia-wsiz/manual-exam-1.ics"] = ('"m1"', manual_exam)
        self.state.events["/konzi/studia-wsiz/lookalike.ics"] = ('"m2"', spoofed_prefix)

        self.state.ics_payload = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:e1\r\n"
            "SUMMARY:IN.INP.010 A W1 2026 Z Architektura systemów komputerowych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261016T162000\r\n"
            "DTEND;TZID=Central European Standard Time:20261016T180000\r\n"
            "LOCATION:https://wsiz.webex.com/wsiz/j.php?MTID=m123\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:e2\r\n"
            "SUMMARY:IN.INP.009 A L4 2026 Z Bazy danych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261017T143000\r\n"
            "DTEND;TZID=Central European Standard Time:20261017T161000\r\n"
            "LOCATION:RZ RA22\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )

        # 1. Dry-run performs zero writes.
        rc_dry, data_dry, _ = self._run_cli("--dry-run")
        self.assertEqual(rc_dry, 0)
        self.assertEqual(data_dry["created"], 2)
        self.assertEqual(data_dry["events_online"], 1)
        self.assertEqual(data_dry["events_onsite"], 1)
        self.assertEqual([r[0] for r in self.state.requests], ["GET", "REPORT"])

        # 2. Live create uses If-None-Match: * and preserves manual events.
        self.state.requests.clear()
        rc1, data1, _ = self._run_cli()
        self.assertEqual(rc1, 0)
        self.assertEqual(data1["created"], 2)
        self.assertEqual(data1["preserved_manual"], 2)
        puts = [r for r in self.state.requests if r[0] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertTrue(all(r[2].get("if-none-match") == "*" for r in puts))
        self.assertEqual(len(self.state.events), 4)

        # 3. Idempotent re-run performs zero PUT/DELETE requests.
        self.state.requests.clear()
        rc2, data2, _ = self._run_cli()
        self.assertEqual(rc2, 0)
        self.assertEqual(data2["unchanged"], 2)
        self.assertEqual([r[0] for r in self.state.requests], ["GET", "REPORT"])

        # 4. Room change on e2 + removal of e1 -> 1 PUT (If-Match), 1 DELETE (If-Match).
        self.state.ics_payload = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:e2\r\n"
            "SUMMARY:IN.INP.009 A L4 2026 Z Bazy danych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261017T143000\r\n"
            "DTEND;TZID=Central European Standard Time:20261017T161000\r\n"
            "LOCATION:RZ RA101\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.state.requests.clear()
        rc3, data3, _ = self._run_cli()
        self.assertEqual(rc3, 0)
        self.assertEqual(data3["updated"], 1)
        self.assertEqual(data3["deleted"], 1)
        self.assertEqual(data3["preserved_manual"], 2)
        muts = [r for r in self.state.requests if r[0] in ("PUT", "DELETE")]
        self.assertEqual(len(muts), 2)
        self.assertTrue(all("if-match" in r[2] for r in muts))

        # 5. Empty feed triggers fail-closed guard (exit 2, 0 deletes).
        self.state.ics_payload = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
        self.state.requests.clear()
        rc4, _, _ = self._run_cli()
        self.assertEqual(rc4, 2)
        self.assertEqual(len(self.state.events), 3)

        # 6. --allow-empty-source clears managed event while keeping manual events.
        self.state.requests.clear()
        rc5, data5, _ = self._run_cli("--allow-empty-source")
        self.assertEqual(rc5, 0)
        self.assertEqual(data5["deleted"], 1)
        self.assertEqual(data5["preserved_manual"], 2)
        self.assertEqual(len(self.state.events), 2)

    def test_http_500_from_feed_aborts_and_redacts_secret_url(self) -> None:
        self.state.events["/konzi/studia-wsiz/managed.ics"] = (
            '"e1"',
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:konzi-wsiz-sync-abc\r\nX-KONZI-MANAGED:wsiz-ics-sync\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n",
        )
        self.state.ics_status = 500
        rc, _, stderr = self._run_cli()
        self.assertEqual(rc, 1)
        self.assertNotIn("/secret-feed/plan.ics", stderr)
        self.assertIn("<WSIZ_ICS_URL>", stderr)
        self.assertIn("/konzi/studia-wsiz/managed.ics", self.state.events)

    def test_rerun_is_idempotent_when_server_reorders_ics_like_radicale(self) -> None:
        self.state.ics_payload = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
            "BEGIN:VEVENT\r\nUID:e1\r\n"
            "SUMMARY:IN.INP.010 A W1 2026 Z Architektura systemów komputerowych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261016T162000\r\n"
            "DTEND;TZID=Central European Standard Time:20261016T180000\r\n"
            "LOCATION:https://wsiz.webex.com/wsiz/j.php?MTID=m123\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:e2\r\n"
            "SUMMARY:IN.INP.009 A L4 2026 Z Bazy danych\r\n"
            "DTSTART;TZID=Central European Standard Time:20261017T143000\r\n"
            "DTEND;TZID=Central European Standard Time:20261017T161000\r\n"
            "LOCATION:RZ RA22\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        rc1, data1, _ = self._run_cli()
        self.assertEqual(rc1, 0)
        self.assertEqual(data1["created"], 2)

        def reorder_like_radicale(ics_text: str) -> str:
            lines = wsiz.unfold_lines(ics_text)
            cal_props: list[str] = []
            ev_props: list[str] = []
            alarms: list[list[str]] = []
            cur_alarm: list[str] | None = None
            in_ev = False
            for line in lines:
                if line == "BEGIN:VEVENT":
                    in_ev = True
                elif line == "END:VEVENT":
                    in_ev = False
                elif line == "BEGIN:VALARM":
                    cur_alarm = []
                elif line == "END:VALARM":
                    assert cur_alarm is not None
                    alarms.append(sorted(cur_alarm))
                    cur_alarm = None
                elif cur_alarm is not None:
                    cur_alarm.append(line)
                elif in_ev:
                    if line.startswith("DTSTAMP:"):
                        ev_props.append("DTSTAMP:20261216T190000Z")
                    else:
                        ev_props.append(line)
                elif not line.startswith(("BEGIN:VCALENDAR", "END:VCALENDAR")):
                    cal_props.append(line)
            rebuilt = [
                "BEGIN:VCALENDAR",
                *sorted(cal_props),
                "BEGIN:VEVENT",
                *sorted(p for p in ev_props if not p.startswith("X-KONZI-")),
                *[item for alarm in alarms for item in ("BEGIN:VALARM", *alarm, "END:VALARM")],
                *sorted(p for p in ev_props if p.startswith("X-KONZI-")),
                "END:VEVENT",
                "END:VCALENDAR",
            ]
            folded: list[str] = []
            for logical in rebuilt:
                folded.extend(wsiz.fold_ics_line(logical))
            return "\r\n".join(folded) + "\r\n"

        for href, (_, body) in list(self.state.events.items()):
            self.state.events[href] = ('"radicale-reordered"', reorder_like_radicale(body))

        self.state.requests.clear()
        rc2, data2, _ = self._run_cli()
        self.assertEqual(rc2, 0)
        self.assertEqual(data2["unchanged"], 2)
        self.assertEqual(data2["created"], 0)
        self.assertEqual(data2["updated"], 0)
        self.assertEqual(data2["deleted"], 0)
        self.assertEqual([r[0] for r in self.state.requests], ["GET", "REPORT"])


class TransportRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.secret_url = "https://outlook.office365.com/owa/calendar/super-secret-token/reachcalendar.ics"
        self.config = wsiz.SyncConfig(
            base_url="https://cal.home.konzi.dev",
            username="radicale-sync",
            password="sync-secret-password",
            ics_url=self.secret_url,
            target_collection="konzi/studia-wsiz",
            uid_prefix="konzi-wsiz-sync-",
            online_reminder="-PT15M",
            default_tz="Europe/Warsaw",
            notify_bin="/nonexistent/notify",
            notify_topic="alerts",
            timeout=5.0,
        )
        self.client = wsiz.WsizSyncClient(self.config)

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
        ok_resp = self._mock_response(200, b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n")
        with (
            mock.patch.object(wsiz.urllib.request, "urlopen", side_effect=[dns_err, dns_err, ok_resp]) as m_open,
            mock.patch.object(wsiz.time, "sleep") as m_sleep,
        ):
            payload = self.client.fetch_ics_feed()
        self.assertIn("BEGIN:VCALENDAR", payload)
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])

    def test_persistent_dns_error_fails_closed_with_secret_url_redacted(self) -> None:
        dns_err = urllib.error.URLError(socket.gaierror(-3, f"failed fetching {self.secret_url}"))
        with (
            mock.patch.object(wsiz.urllib.request, "urlopen", side_effect=[dns_err, dns_err, dns_err]) as m_open,
            mock.patch.object(wsiz.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(wsiz.SyncError) as ctx:
                self.client.fetch_ics_feed()
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])
        msg = str(ctx.exception)
        self.assertNotIn(self.secret_url, msg)
        self.assertIn("<WSIZ_ICS_URL>", msg)

    def test_http_error_is_never_retried(self) -> None:
        http_err = urllib.error.HTTPError(
            url=self.secret_url,
            code=500,
            msg="Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"feed boom"),
        )
        with (
            mock.patch.object(wsiz.urllib.request, "urlopen", side_effect=http_err) as m_open,
            mock.patch.object(wsiz.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(wsiz.SyncError):
                self.client.fetch_ics_feed()
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
