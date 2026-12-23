"""Unit and mock-server integration tests for radicale-carddav-sync.py."""

from __future__ import annotations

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
    / "radicale-carddav-sync.py"
)

_SPEC = importlib.util.spec_from_file_location("radicale_carddav_sync", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
sync = importlib.util.module_from_spec(_SPEC)
sys.modules["radicale_carddav_sync"] = sync
_SPEC.loader.exec_module(sync)


class VCardParserTests(unittest.TestCase):
    """Test vCard 3.0/4.0 unfolding, unescaping, date formats, and UID stability."""

    def test_parses_bday_and_apple_x_abdate_with_utf8_folding(self) -> None:
        vcard = (
            "BEGIN:VCARD\r\n"
            "VERSION:3.0\r\n"
            "UID:contact-pl-1\r\n"
            "FN:Łukasz Żółć\\, Św.\r\n"
            " \r\n"
            "BDAY:1994-03-04\r\n"
            "item1.X-ABDATE:2018-06-15\r\n"
            "item1.X-ABLABEL:_$!<Anniversary>!$_\r\n"
            "item2.X-ABDATE:2020-04-23\r\n"
            "item2.X-ABLABEL:Imieniny\r\n"
            "item3.X-ABDATE:--11-02\r\n"
            "item3.X-ABLABEL:_$!<Other>!$_\r\n"
            "END:VCARD\r\n"
        )
        events, has_name, warnings = sync.parse_vcard_events(vcard)
        self.assertTrue(has_name)
        self.assertEqual(warnings, [])
        self.assertEqual(len(events), 4)

        by_kind = {(e.kind, e.label): e for e in events}
        self.assertIn(("bday", "Urodziny"), by_kind)
        self.assertEqual(by_kind[("bday", "Urodziny")].display_name, "Łukasz Żółć, Św.")
        self.assertEqual((by_kind[("bday", "Urodziny")].year, by_kind[("bday", "Urodziny")].month, by_kind[("bday", "Urodziny")].day), (1994, 3, 4))

        self.assertIn(("anniversary", "Rocznica"), by_kind)
        self.assertEqual(by_kind[("anniversary", "Rocznica")].year, 2018)

        self.assertIn(("custom", "Imieniny"), by_kind)
        self.assertEqual((by_kind[("custom", "Imieniny")].month, by_kind[("custom", "Imieniny")].day), (4, 23))

        self.assertIn(("occasion", "Okazja"), by_kind)
        occ = by_kind[("occasion", "Okazja")]
        self.assertIsNone(occ.year)
        self.assertEqual((occ.month, occ.day), (11, 2))

    def test_supports_vcard4_anniversary_basic_dates_leap_year_and_omit_year(self) -> None:
        vcard = (
            "BEGIN:VCARD\n"
            "VERSION:4.0\n"
            "UID:contact-v4\n"
            "N:Kowalska;Anna;;;\n"
            "BDAY;X-APPLE-OMIT-YEAR=1604:1604-02-29\n"
            "ANNIVERSARY:20160229\n"
            "END:VCARD\n"
        )
        events, has_name, warnings = sync.parse_vcard_events(vcard)
        self.assertTrue(has_name)
        self.assertEqual(warnings, [])
        self.assertEqual(len(events), 2)
        bday = [e for e in events if e.kind == "bday"][0]
        anniv = [e for e in events if e.kind == "anniversary"][0]
        self.assertEqual(bday.display_name, "Anna Kowalska")
        self.assertIsNone(bday.year)
        self.assertEqual((bday.month, bday.day), (2, 29))
        self.assertEqual((anniv.year, anniv.month, anniv.day), (2016, 2, 29))

    def test_uid_stability_across_item_renumbering_and_rename(self) -> None:
        v1 = (
            "BEGIN:VCARD\nVERSION:3.0\nUID:same-uid\nFN:Jan A\n"
            "BDAY:1990-01-02\n"
            "item1.X-ABDATE:2020-05-06\nitem1.X-ABLABEL:_$!<Anniversary>!$_\n"
            "END:VCARD\n"
        )
        v2 = (
            "BEGIN:VCARD\nVERSION:3.0\nUID:same-uid\nFN:Jan B\n"
            "BDAY:1990-01-02\n"
            "item4.X-ABDATE:2020-05-06\nitem4.X-ABLABEL:_$!<Anniversary>!$_\n"
            "END:VCARD\n"
        )
        ev1, _, _ = sync.parse_vcard_events(v1)
        ev2, _, _ = sync.parse_vcard_events(v2)
        self.assertEqual([e.uid for e in ev1], [e.uid for e in ev2])

    def test_malformed_dates_and_missing_names_do_not_crash(self) -> None:
        bad_date_vcard = (
            "BEGIN:VCARD\nVERSION:3.0\nUID:bad-date\nFN:Test User\n"
            "BDAY:2023-02-30\nX-ABDATE:garbage\nEND:VCARD\n"
        )
        events, has_name, warnings = sync.parse_vcard_events(bad_date_vcard)
        self.assertTrue(has_name)
        self.assertEqual(events, [])
        self.assertEqual(len(warnings), 2)

        no_name_vcard = "BEGIN:VCARD\nVERSION:3.0\nUID:no-name\nBDAY:1999-01-01\nEND:VCARD\n"
        events2, has_name2, warnings2 = sync.parse_vcard_events(no_name_vcard)
        self.assertFalse(has_name2)
        self.assertEqual(events2, [])
        self.assertEqual(len(warnings2), 1)

    def test_group_vcard_is_ignored(self) -> None:
        group_vcard = "BEGIN:VCARD\nVERSION:4.0\nUID:grp-1\nKIND:group\nFN:Rodzina\nEND:VCARD\n"
        events, has_name, warnings = sync.parse_vcard_events(group_vcard)
        self.assertTrue(has_name)
        self.assertEqual(events, [])
        self.assertEqual(warnings, [])


class ICSGenerationTests(unittest.TestCase):
    """Test RFC 5545 rendering, UTF-8 folding, reminders, and ownership checks."""

    def test_render_ics_formatting_folding_and_alarms(self) -> None:
        event = sync.ContactEvent(
            uid="konzi-carddav-sync-0123456789abcdef",
            source_uid="src-1",
            kind="bday",
            label="Urodziny",
            display_name="Żółć Świętosław Bardzo Długie Nazwisko Testowe Ćma",
            month=2,
            day=29,
            year=1996,
        )
        stamp1 = datetime.datetime(2026, 12, 16, 8, 0, 0, tzinfo=datetime.timezone.utc)
        stamp2 = datetime.datetime(2026, 12, 16, 10, 0, 0, tzinfo=datetime.timezone.utc)
        ics1 = sync.render_ics(event, ("-P6DT6H", "-PT6H"), dtstamp=stamp1)
        ics2 = sync.render_ics(event, ("-P6DT6H", "-PT6H"), dtstamp=stamp2)

        self.assertIn("\r\n", ics1)
        for phys_line in ics1.split("\r\n"):
            if phys_line:
                self.assertLessEqual(len(phys_line.encode("utf-8")), 75)

        self.assertEqual(sync.canonicalize_ics(ics1), sync.canonicalize_ics(ics2))
        self.assertIn("DTSTART;VALUE=DATE:19960229\r\n", ics1)
        self.assertIn("DTEND;VALUE=DATE:19960301\r\n", ics1)
        self.assertIn("RRULE:FREQ=YEARLY\r\n", ics1)
        self.assertIn("TRANSP:TRANSPARENT\r\n", ics1)
        self.assertIn("DESCRIPTION:Rocznik: 1996\r\n", ics1)
        self.assertIn("X-KONZI-MANAGED:carddav-sync\r\n", ics1)
        self.assertIn("TRIGGER:-P6DT6H\r\n", ics1)
        self.assertIn("TRIGGER:-PT6H\r\n", ics1)

    def test_yearless_event_uses_anchor_year_2000_and_omits_year_description(self) -> None:
        event = sync.ContactEvent(
            uid="konzi-carddav-sync-fedcba9876543210",
            source_uid="src-2",
            kind="occasion",
            label="Okazja",
            display_name="Ktoś",
            month=5,
            day=1,
            year=None,
        )
        ics = sync.render_ics(event, ("-PT6H",))
        self.assertIn("DTSTART;VALUE=DATE:20000501\r\n", ics)
        self.assertNotIn("Rocznik:", ics)
        self.assertNotIn("Rok:", ics)

    def test_strict_ownership_requires_prefix_and_marker_at_vevent_scope(self) -> None:
        only_prefix = sync.RemoteResource(
            href="/cal/a.ics",
            etag='"1"',
            body="BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:konzi-carddav-sync-fake\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n",
        )
        self.assertFalse(sync.inspect_existing_event(only_prefix, "konzi-carddav-sync-").is_managed)

        marker_in_valarm = sync.RemoteResource(
            href="/cal/b.ics",
            etag='"2"',
            body=(
                "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:konzi-carddav-sync-fake\r\n"
                "BEGIN:VALARM\r\nX-KONZI-MANAGED:carddav-sync\r\nEND:VALARM\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n"
            ),
        )
        self.assertFalse(sync.inspect_existing_event(marker_in_valarm, "konzi-carddav-sync-").is_managed)

        valid_managed = sync.RemoteResource(
            href="/cal/c.ics",
            etag='"3"',
            body=(
                "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:konzi-carddav-sync-real\r\n"
                "X-KONZI-MANAGED:carddav-sync\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
            ),
        )
        self.assertTrue(sync.inspect_existing_event(valid_managed, "konzi-carddav-sync-").is_managed)

    def test_canonicalize_ics_ignores_radicale_vobject_reordering(self) -> None:
        event = sync.ContactEvent(
            uid="konzi-carddav-sync-0123456789abcdef",
            source_uid="src-1",
            kind="bday",
            label="Urodziny",
            display_name="Jan, Kowalski",
            month=5,
            day=15,
            year=1995,
        )
        rendered = sync.render_ics(
            event,
            ("-P6DT6H", "-PT6H"),
            dtstamp=datetime.datetime(2026, 12, 16, 12, 0, tzinfo=datetime.timezone.utc),
        )
        radicale_serialized = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "PRODID:-//KonZi//Radicale CardDAV Sync 1.0//PL\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:konzi-carddav-sync-0123456789abcdef\r\n"
            "DTSTART;VALUE=DATE:19950515\r\n"
            "DTEND;VALUE=DATE:19950516\r\n"
            "CATEGORIES:Rocznice i Okazje\r\n"
            "CLASS:PRIVATE\r\n"
            "DESCRIPTION:Rocznik: 1995\r\n"
            "DTSTAMP:20261216T180000Z\r\n"
            "RRULE:FREQ=YEARLY\r\n"
            "STATUS:CONFIRMED\r\n"
            "SUMMARY:🎂 Urodziny: Jan\\, Kowalski\r\n"
            "TRANSP:TRANSPARENT\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:🎂 Urodziny: Jan\\, Kowalski\r\n"
            "TRIGGER:-P6DT6H\r\n"
            "END:VALARM\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:🎂 Urodziny: Jan\\, Kowalski\r\n"
            "TRIGGER:-PT6H\r\n"
            "END:VALARM\r\n"
            "X-KONZI-MANAGED:carddav-sync\r\n"
            "X-KONZI-SOURCE-UID:src-1\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.assertEqual(sync.canonicalize_ics(rendered), sync.canonicalize_ics(radicale_serialized))

        changed_trigger = radicale_serialized.replace("TRIGGER:-PT6H", "TRIGGER:-PT1H")
        self.assertNotEqual(sync.canonicalize_ics(rendered), sync.canonicalize_ics(changed_trigger))

        changed_summary = radicale_serialized.replace("Jan\\, Kowalski", "Jan Nowak", 1)
        self.assertNotEqual(sync.canonicalize_ics(rendered), sync.canonicalize_ics(changed_summary))


class _MockDAVState:
    def __init__(self) -> None:
        self.vcards: dict[str, tuple[str, str]] = {}
        self.events: dict[str, tuple[str, str]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.carddav_status: int = 200
        self.etag_counter: int = 1

    def next_etag(self) -> str:
        self.etag_counter += 1
        return f'"etag-{self.etag_counter}"'


def _make_handler(state: _MockDAVState):
    class MockDAVHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_auth(self) -> bool:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Basic "):
                self.send_response(401)
                self.end_headers()
                return False
            return True

        def do_REPORT(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            path = unquote(self.path)
            state.requests.append(("REPORT", path, dict(self.headers)))

            if path == "/konzi/kontakty/":
                if state.carddav_status != 200:
                    self.send_response(state.carddav_status)
                    self.end_headers()
                    self.wfile.write(b"mock carddav failure")
                    return
                responses = []
                for href, (etag, body) in sorted(state.vcards.items()):
                    responses.append(
                        f"<D:response>"
                        f"<D:href>{escape(href)}</D:href>"
                        f"<D:propstat>"
                        f"<D:prop><D:getetag>{escape(etag)}</D:getetag>"
                        f"<C:address-data>{escape(body)}</C:address-data></D:prop>"
                        f"<D:status>HTTP/1.1 200 OK</D:status>"
                        f"</D:propstat>"
                        f"</D:response>"
                    )
                xml_body = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
                    + "".join(responses)
                    + "</D:multistatus>"
                ).encode("utf-8")
                self.send_response(207)
                self.send_header("Content-Type", "application/xml; charset=utf-8")
                self.end_headers()
                self.wfile.write(xml_body)
                return

            if path == "/konzi/rocznice/":
                responses = []
                for href, (etag, body) in sorted(state.events.items()):
                    responses.append(
                        f"<D:response>"
                        f"<D:href>{escape(href)}</D:href>"
                        f"<D:propstat>"
                        f"<D:prop><D:getetag>{escape(etag)}</D:getetag>"
                        f"<C:calendar-data>{escape(body)}</C:calendar-data></D:prop>"
                        f"<D:status>HTTP/1.1 200 OK</D:status>"
                        f"</D:propstat>"
                        f"</D:response>"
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
                return

            self.send_response(404)
            self.end_headers()

        def do_PUT(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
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
            if not self._check_auth():
                return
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

    return MockDAVHandler


class MockDAVIntegrationTests(unittest.TestCase):
    """End-to-end HTTP reconciliation tests against a local mock CalDAV/CardDAV server."""

    def setUp(self) -> None:
        self.state = _MockDAVState()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.tmp_dir = tempfile.TemporaryDirectory()
        self.env_path = Path(self.tmp_dir.name) / "sync.env"
        self.env_path.write_text(
            f'RADICALE_BASE_URL="http://127.0.0.1:{self.port}"\n'
            'RADICALE_SYNC_USER="radicale-sync"\n'
            'RADICALE_SYNC_PASSWORD="test-secret-password"\n'
            'RADICALE_SYNC_CONTACTS_COLLECTION="konzi/kontakty"\n'
            'RADICALE_SYNC_TARGET_COLLECTION="konzi/rocznice"\n'
            'RADICALE_SYNC_REMINDERS="-P6DT6H,-PT6H"\n'
            'RADICALE_SYNC_UID_PREFIX="konzi-carddav-sync-"\n',
            encoding="utf-8",
        )
        # Ensure host environment variables cannot leak into tests.
        self._saved_env = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("RADICALE_")}

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp_dir.cleanup()
        os.environ.update(self._saved_env)

    def _run_cli(self, *extra: str) -> tuple[int, dict[str, Any]]:
        from io import StringIO
        import contextlib

        stdout_buf = StringIO()
        stderr_buf = StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            rc = sync.main(["--env-file", str(self.env_path), "--json", *extra])
        data = json.loads(stdout_buf.getvalue()) if stdout_buf.getvalue().strip() else {}
        return rc, data

    def test_full_lifecycle_create_idempotent_update_delete_and_preserve_manual(self) -> None:
        manual_plain = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:manual-mothers-day\r\nSUMMARY:Dzień Matki\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        manual_spoofed_prefix = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:konzi-carddav-sync-manual-no-marker\r\nSUMMARY:Manual Lookalike\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        self.state.events["/konzi/rocznice/manual-mothers-day.ics"] = ('"m1"', manual_plain)
        self.state.events["/konzi/rocznice/lookalike.ics"] = ('"m2"', manual_spoofed_prefix)

        self.state.vcards["/konzi/kontakty/c1.vcf"] = (
            '"v1"',
            "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Ola\r\n"
            "BDAY:1998-07-10\r\n"
            "item1.X-ABDATE:2022-09-01\r\nitem1.X-ABLABEL:_$!<Anniversary>!$_\r\n"
            "END:VCARD\r\n",
        )

        # 1. Dry-run performs zero writes.
        rc_dry, data_dry = self._run_cli("--dry-run")
        self.assertEqual(rc_dry, 0)
        self.assertEqual(data_dry["created"], 2)
        self.assertEqual(data_dry["preserved_manual"], 2)
        self.assertEqual([r[0] for r in self.state.requests], ["REPORT", "REPORT"])

        # 2. Live create uses If-None-Match: * and preserves manual events.
        self.state.requests.clear()
        rc1, data1 = self._run_cli()
        self.assertEqual(rc1, 0)
        self.assertEqual(data1["created"], 2)
        self.assertEqual(data1["preserved_manual"], 2)
        puts = [r for r in self.state.requests if r[0] == "PUT"]
        self.assertEqual(len(puts), 2)
        self.assertTrue(all(r[2].get("if-none-match") == "*" for r in puts))
        self.assertEqual(len(self.state.events), 4)

        # 3. Idempotent re-run performs zero PUT/DELETE requests.
        self.state.requests.clear()
        rc2, data2 = self._run_cli()
        self.assertEqual(rc2, 0)
        self.assertEqual(data2["unchanged"], 2)
        self.assertEqual(data2["created"], 0)
        self.assertEqual(data2["updated"], 0)
        self.assertEqual(data2["deleted"], 0)
        self.assertEqual([r[0] for r in self.state.requests], ["REPORT", "REPORT"])

        # 4. Rename contact + remove anniversary -> 1 update (If-Match), 1 delete (If-Match).
        self.state.vcards["/konzi/kontakty/c1.vcf"] = (
            '"v2"',
            "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Ola Nowak\r\n"
            "BDAY:1998-07-10\r\n"
            "END:VCARD\r\n",
        )
        self.state.requests.clear()
        rc3, data3 = self._run_cli()
        self.assertEqual(rc3, 0)
        self.assertEqual(data3["updated"], 1)
        self.assertEqual(data3["deleted"], 1)
        self.assertEqual(data3["preserved_manual"], 2)
        muts = [r for r in self.state.requests if r[0] in ("PUT", "DELETE")]
        self.assertEqual(len(muts), 2)
        self.assertTrue(all("if-match" in r[2] for r in muts))
        self.assertIn("/konzi/rocznice/manual-mothers-day.ics", self.state.events)
        self.assertIn("/konzi/rocznice/lookalike.ics", self.state.events)
        self.assertEqual(len(self.state.events), 3)

        # 5. Empty CardDAV source fails closed (exit 2, 0 deletes) unless overridden.
        self.state.vcards.clear()
        self.state.requests.clear()
        rc4, _ = self._run_cli()
        self.assertEqual(rc4, 2)
        self.assertEqual([r[0] for r in self.state.requests], ["REPORT", "REPORT"])
        self.assertEqual(len(self.state.events), 3)

        # 6. --allow-empty-source deletes remaining managed event, still preserves manual events.
        self.state.requests.clear()
        rc5, data5 = self._run_cli("--allow-empty-source")
        self.assertEqual(rc5, 0)
        self.assertEqual(data5["deleted"], 1)
        self.assertEqual(data5["preserved_manual"], 2)
        self.assertEqual(len(self.state.events), 2)

    def test_http_500_from_carddav_aborts_without_deletes(self) -> None:
        self.state.events["/konzi/rocznice/managed.ics"] = (
            '"e1"',
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:konzi-carddav-sync-abc\r\nX-KONZI-MANAGED:carddav-sync\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n",
        )
        self.state.carddav_status = 500
        rc, _ = self._run_cli()
        self.assertEqual(rc, 1)
        self.assertEqual([r[0] for r in self.state.requests], ["REPORT"])
        self.assertIn("/konzi/rocznice/managed.ics", self.state.events)

    def test_rerun_is_idempotent_when_server_reorders_ics_like_radicale(self) -> None:
        self.state.vcards["/konzi/kontakty/c1.vcf"] = (
            '"v1"',
            "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Ola Nowak\r\n"
            "BDAY:1998-07-10\r\n"
            "END:VCARD\r\n",
        )
        rc1, data1 = self._run_cli()
        self.assertEqual(rc1, 0)
        self.assertEqual(data1["created"], 1)

        stored_href, (_, _) = next(iter(self.state.events.items()))
        event_uid = stored_href.rsplit("/", 1)[-1].removesuffix(".ics")
        radicale_reordered = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "PRODID:-//KonZi//Radicale CardDAV Sync 1.0//PL\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{event_uid}\r\n"
            "DTSTART;VALUE=DATE:19980710\r\n"
            "DTEND;VALUE=DATE:19980711\r\n"
            "CATEGORIES:Rocznice i Okazje\r\n"
            "CLASS:PRIVATE\r\n"
            "DESCRIPTION:Rocznik: 1998\r\n"
            "DTSTAMP:20261216T190000Z\r\n"
            "RRULE:FREQ=YEARLY\r\n"
            "STATUS:CONFIRMED\r\n"
            "SUMMARY:🎂 Urodziny: Ola Nowak\r\n"
            "TRANSP:TRANSPARENT\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:🎂 Urodziny: Ola Nowak\r\n"
            "TRIGGER:-P6DT6H\r\n"
            "END:VALARM\r\n"
            "BEGIN:VALARM\r\n"
            "ACTION:DISPLAY\r\n"
            "DESCRIPTION:🎂 Urodziny: Ola Nowak\r\n"
            "TRIGGER:-PT6H\r\n"
            "END:VALARM\r\n"
            "X-KONZI-MANAGED:carddav-sync\r\n"
            "X-KONZI-SOURCE-UID:c1\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        self.state.events[stored_href] = ('"radicale-etag-1"', radicale_reordered)
        self.state.requests.clear()

        rc2, data2 = self._run_cli()
        self.assertEqual(rc2, 0)
        self.assertEqual(data2["unchanged"], 1)
        self.assertEqual(data2["created"], 0)
        self.assertEqual(data2["updated"], 0)
        self.assertEqual(data2["deleted"], 0)
        self.assertEqual([r[0] for r in self.state.requests], ["REPORT", "REPORT"])


class TransportRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = sync.SyncConfig(
            base_url="https://cal.home.konzi.dev",
            username="radicale-sync",
            password="sync-secret-password",
            contacts_collection="konzi/kontakty",
            target_collection="konzi/rocznice",
            reminders=("-P6DT6H", "-PT6H"),
            uid_prefix="konzi-carddav-sync-",
            notify_bin="/nonexistent/notify",
            notify_topic="alerts",
            timeout=5.0,
        )
        self.client = sync.RadicaleDAVClient(self.config)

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
        ok_resp = self._mock_response(207, b'<D:multistatus xmlns:D="DAV:"/>')
        with (
            mock.patch.object(sync.urllib.request, "urlopen", side_effect=[dns_err, dns_err, ok_resp]) as m_open,
            mock.patch.object(sync.time, "sleep") as m_sleep,
        ):
            resources = self.client.fetch_vcards()
        self.assertEqual(resources, [])
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])

    def test_persistent_dns_error_fails_closed(self) -> None:
        dns_err = urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
        with (
            mock.patch.object(sync.urllib.request, "urlopen", side_effect=[dns_err, dns_err, dns_err]) as m_open,
            mock.patch.object(sync.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(sync.SyncError):
                self.client.fetch_vcards()
        self.assertEqual(m_open.call_count, 3)
        self.assertEqual([c.args[0] for c in m_sleep.call_args_list], [2.0, 5.0])

    def test_http_error_is_never_retried(self) -> None:
        http_err = urllib.error.HTTPError(
            url="https://cal.home.konzi.dev/konzi/kontakty/",
            code=500,
            msg="Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"server boom"),
        )
        with (
            mock.patch.object(sync.urllib.request, "urlopen", side_effect=http_err) as m_open,
            mock.patch.object(sync.time, "sleep") as m_sleep,
        ):
            with self.assertRaises(sync.SyncError):
                self.client.fetch_vcards()
        self.assertEqual(m_open.call_count, 1)
        m_sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
