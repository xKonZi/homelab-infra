from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error


SCRIPT_PATH = Path(__file__).resolve().parent.parent / "ansible" / "roles" / "firefly" / "files" / "firefly-jobs.py"
SPEC = importlib.util.spec_from_file_location("firefly_jobs", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
firefly_jobs = importlib.util.module_from_spec(SPEC)
sys.modules["firefly_jobs"] = firefly_jobs
SPEC.loader.exec_module(firefly_jobs)


class FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def make_http_error(url: str, status: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, f"HTTP {status}", hdrs={}, fp=io.BytesIO(body.encode("utf-8")))


class FireflyCronTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmpdir.name) / "state"
        self.state_dir.mkdir()
        self.cfg = {
            "FIREFLY_BASE_URL": "https://budget.home.konzi.dev",
            "FIREFLY_STATIC_CRON_TOKEN": "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",
            "FIREFLY_AUTO_IMPORT_SECRET": "secret_auto_import_123456",
            "FIREFLY_JOBS_STATE_DIR": str(self.state_dir),
            "HOMELAB_NOTIFY_BIN": "/usr/local/bin/homelab-notify",
            "FIREFLY_NTFY_ALERTS_TOPIC": "alerts",
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_cron_success_http_200(self) -> None:
        calls: list[str] = []

        def fake_open(req, timeout=60):
            calls.append(req.full_url)
            return FakeResponse(200, '{"message":"OK"}')

        rc = firefly_jobs.run_cron(self.cfg, notify_on_error=True, opener=fake_open, sleeper=lambda _: None)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.state_dir / "cron-failed").exists())

    def test_cron_retries_transient_dns_error_and_recovers(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        def fake_open(req, timeout=60):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
            return FakeResponse(200, "OK")

        rc = firefly_jobs.run_cron(self.cfg, notify_on_error=True, opener=fake_open, sleeper=sleeps.append)
        self.assertEqual(rc, 0)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [2.0, 5.0])

    def test_cron_failure_redacts_secret_and_recovers_with_low_alert(self) -> None:
        secret = self.cfg["FIREFLY_STATIC_CRON_TOKEN"]
        notifications: list[tuple] = []

        def fake_notify(notify_bin, topic, priority, tags, title, message, **kwargs):
            notifications.append((topic, priority, title, message))
            return True

        def fail_open(req, timeout=60):
            raise make_http_error(req.full_url, 500, f"boom token={secret}")

        with mock.patch.object(firefly_jobs, "send_notify", side_effect=fake_notify):
            rc_fail = firefly_jobs.run_cron(self.cfg, notify_on_error=True, opener=fail_open, sleeper=lambda _: None)
            self.assertEqual(rc_fail, 1)
            self.assertTrue((self.state_dir / "cron-failed").exists())
            self.assertEqual(len(notifications), 1)
            topic, priority, title, message = notifications[0]
            self.assertEqual(topic, "alerts")
            self.assertEqual(priority, "high")
            self.assertNotIn(secret, message)
            self.assertIn("***REDACTED***", message)

            rc_ok = firefly_jobs.run_cron(
                self.cfg,
                notify_on_error=True,
                opener=lambda req, timeout=60: FakeResponse(200, "OK"),
                sleeper=lambda _: None,
            )
            self.assertEqual(rc_ok, 0)
            self.assertFalse((self.state_dir / "cron-failed").exists())
            self.assertEqual(len(notifications), 2)
            self.assertEqual(notifications[1][1], "low")
            self.assertIn("recovered", notifications[1][2].lower())


class FireflyAutoimportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.import_dir = Path(self.tmpdir.name) / "import"
        self.state_dir = Path(self.tmpdir.name) / "state"
        self.import_dir.mkdir()
        self.state_dir.mkdir()
        self.cfg = {
            "FIREFLY_IMPORTER_BASE_URL": "https://import.home.konzi.dev",
            "FIREFLY_AUTO_IMPORT_SECRET": "auto_import_secret_98765",
            "FIREFLY_IMPORTER_ACCESS_TOKEN_SET": "1",
            "FIREFLY_IMPORT_DIR": str(self.import_dir),
            "FIREFLY_JOBS_STATE_DIR": str(self.state_dir),
            "FIREFLY_PSD2_WARN_DAYS": "7",
            "HOMELAB_NOTIFY_BIN": "/usr/local/bin/homelab-notify",
            "FIREFLY_NTFY_ALERTS_TOPIC": "alerts",
            "FIREFLY_NTFY_REMINDERS_TOPIC": "reminders",
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_day1_skip_when_pat_not_set(self) -> None:
        self.cfg["FIREFLY_IMPORTER_ACCESS_TOKEN_SET"] = "0"
        (self.import_dir / "pekao.json").write_text("{}", encoding="utf-8")
        called = False

        def fail_if_called(req, timeout=180):
            nonlocal called
            called = True
            return FakeResponse(200, "{}")

        rc = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=fail_if_called)
        self.assertEqual(rc, 0)
        self.assertFalse(called)

    def test_day1_skip_when_no_json_files(self) -> None:
        called = False

        def fail_if_called(req, timeout=180):
            nonlocal called
            called = True
            return FakeResponse(200, "{}")

        rc = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=fail_if_called)
        self.assertEqual(rc, 0)
        self.assertFalse(called)

    def test_autoimport_success_posts_secret_and_directory(self) -> None:
        (self.import_dir / "pekao.json").write_text(json.dumps({"version": 3}), encoding="utf-8")
        captured: dict[str, str] = {}

        def fake_open(req, timeout=180):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["body"] = req.data.decode("utf-8")
            return FakeResponse(200, '{"message":"Seems to have worked!"}')

        rc = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=fake_open, sleeper=lambda _: None)
        self.assertEqual(rc, 0)
        self.assertEqual(captured["method"], "POST")
        self.assertTrue(captured["url"].endswith("/autoimport"))
        self.assertIn("directory=%2Fimport", captured["body"])
        self.assertIn(self.cfg["FIREFLY_AUTO_IMPORT_SECRET"], captured["body"])

    def test_psd2_error_classification_and_redaction(self) -> None:
        (self.import_dir / "pekao.json").write_text(json.dumps({"version": 3}), encoding="utf-8")
        secret = self.cfg["FIREFLY_AUTO_IMPORT_SECRET"]
        notifications: list[tuple] = []

        def fake_notify(notify_bin, topic, priority, tags, title, message, **kwargs):
            notifications.append((topic, priority, title, message))
            return True

        def fail_open(req, timeout=180):
            return FakeResponse(401, json.dumps({"error": f"Enable Banking consent expired ({secret})"}))

        with mock.patch.object(firefly_jobs, "send_notify", side_effect=fake_notify):
            rc = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=fail_open, sleeper=lambda _: None)

        self.assertEqual(rc, 1)
        self.assertEqual(len(notifications), 1)
        topic, priority, title, message = notifications[0]
        self.assertEqual(topic, "alerts")
        self.assertEqual(priority, "high")
        self.assertIn("PSD2", title)
        self.assertIn("https://import.home.konzi.dev", message)
        self.assertNotIn(secret, message)
        self.assertIn("***REDACTED***", message)

    def test_generic_import_error_not_mislabeled_as_psd2(self) -> None:
        (self.import_dir / "csv.json").write_text(json.dumps({"version": 3}), encoding="utf-8")
        notifications: list[tuple] = []

        def fake_notify(notify_bin, topic, priority, tags, title, message, **kwargs):
            notifications.append((topic, priority, title, message))
            return True

        def fail_open(req, timeout=180):
            return FakeResponse(200, json.dumps({"error": "No files found."}))

        with mock.patch.object(firefly_jobs, "send_notify", side_effect=fake_notify):
            rc = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=fail_open, sleeper=lambda _: None)

        self.assertEqual(rc, 1)
        self.assertEqual(len(notifications), 1)
        self.assertNotIn("PSD2", notifications[0][2])

    def test_proactive_psd2_valid_until_warning_and_daily_dedup(self) -> None:
        now = datetime(2027, 3, 20, 8, 0, tzinfo=timezone.utc)
        soon_iso = (now + timedelta(days=5)).isoformat()
        soon_epoch = int((now + timedelta(days=2)).timestamp())
        (self.import_dir / "pekao-iso.json").write_text(
            json.dumps({"eb_sessions": [{"valid_until": soon_iso}]}),
            encoding="utf-8",
        )
        (self.import_dir / "pekao-epoch.json").write_text(
            json.dumps({"eb_sessions": [{"access": {"valid_until": soon_epoch}}]}),
            encoding="utf-8",
        )

        notifications: list[tuple] = []

        def fake_notify(notify_bin, topic, priority, tags, title, message, **kwargs):
            notifications.append((topic, priority, title, message))
            return True

        def ok_open(req, timeout=180):
            return FakeResponse(200, '{"message":"Seems to have worked!"}')

        with mock.patch.object(firefly_jobs, "send_notify", side_effect=fake_notify):
            rc1 = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=ok_open, now=now)
            rc2 = firefly_jobs.run_autoimport(self.cfg, notify_on_error=True, opener=ok_open, now=now)

        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0][0], "reminders")
        self.assertEqual(notifications[0][1], "default")
        self.assertIn("wkrótce wygasa", notifications[0][2])

    def test_proactive_psd2_expired_uses_high_priority(self) -> None:
        now = datetime(2027, 3, 20, 8, 0, tzinfo=timezone.utc)
        expired_iso = (now - timedelta(days=1)).isoformat()
        (self.import_dir / "pekao.json").write_text(
            json.dumps({"sessions": [{"valid_until": expired_iso}]}),
            encoding="utf-8",
        )
        notifications: list[tuple] = []

        def fake_notify(notify_bin, topic, priority, tags, title, message, **kwargs):
            notifications.append((topic, priority, title, message))
            return True

        with mock.patch.object(firefly_jobs, "send_notify", side_effect=fake_notify):
            rc = firefly_jobs.run_autoimport(
                self.cfg,
                notify_on_error=True,
                opener=lambda req, timeout=180: FakeResponse(200, '{"message":"OK"}'),
                now=now,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0][0], "reminders")
        self.assertEqual(notifications[0][1], "high")
        self.assertIn("wygasła", notifications[0][2])


if __name__ == "__main__":
    unittest.main()
