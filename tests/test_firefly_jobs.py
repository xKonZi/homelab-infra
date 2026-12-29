from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

sys.dont_write_bytecode = True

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
        self.assertEqual(calls, ["https://budget.home.konzi.dev/api/v1/cron/a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"])
        self.assertFalse((self.state_dir / "cron-failed").exists())

    def test_cron_retries_transient_dns_error_and_recovers(self) -> None:
        attempts = 0
        sleeps: list[float] = []

        def fake_open(req, timeout=60):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
            return FakeResponse(200, '{"message":"OK"}')

        rc = firefly_jobs.run_cron(self.cfg, opener=fake_open, sleeper=sleeps.append)
        self.assertEqual(rc, 0)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [2.0, 5.0])

    def test_cron_does_not_retry_http_500_and_redacts_token(self) -> None:
        attempts = 0
        token = self.cfg["FIREFLY_STATIC_CRON_TOKEN"]

        def fake_open(req, timeout=60):
            nonlocal attempts
            attempts += 1
            raise make_http_error(req.full_url, 500, f'{{"message":"bad token {token}"}}')

        with mock.patch.object(firefly_jobs, "send_notify", return_value=True) as notify_mock:
            rc = firefly_jobs.run_cron(self.cfg, notify_on_error=True, opener=fake_open, sleeper=lambda _: None)

        self.assertEqual(rc, 1)
        self.assertEqual(attempts, 1)
        self.assertTrue((self.state_dir / "cron-failed").is_file())
        sent_msg = notify_mock.call_args.args[5]
        self.assertNotIn(token, sent_msg)
        self.assertIn("***REDACTED***", sent_msg)

    def test_cron_sends_recovery_when_marker_exists(self) -> None:
        marker = self.state_dir / "cron-failed"
        marker.write_text("previous error\n", encoding="utf-8")

        with mock.patch.object(firefly_jobs, "send_notify", return_value=True) as notify_mock:
            rc = firefly_jobs.run_cron(
                self.cfg,
                notify_on_error=True,
                opener=lambda req, timeout=60: FakeResponse(200, '{"message":"OK"}'),
                sleeper=lambda _: None,
            )

        self.assertEqual(rc, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(notify_mock.call_args.args[4], "Firefly III cron recovered")

    def test_parser_only_accepts_cron_command(self) -> None:
        parser = firefly_jobs.build_parser()
        args = parser.parse_args(["cron", "--dry-run"])
        self.assertEqual(args.command, "cron")
        with self.assertRaises(SystemExit):
            parser.parse_args(["autoimport"])

    def test_dry_run_redacts_token(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = firefly_jobs.run_cron(self.cfg, dry_run=True)
        self.assertEqual(rc, 0)
        output = buf.getvalue()
        self.assertNotIn(self.cfg["FIREFLY_STATIC_CRON_TOKEN"], output)
        self.assertIn("***REDACTED***", output)


if __name__ == "__main__":
    unittest.main()
