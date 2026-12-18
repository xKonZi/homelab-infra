"""Unit and mock-server integration tests for hub auto-reclaim and healthcheck grace."""

from __future__ import annotations

import contextlib
import datetime as dt
import http.server
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
AUTO_RECLAIM_PATH = (
    REPO_ROOT / "ansible" / "roles" / "agent_host" / "files" / "agy-hub-auto-reclaim.py"
)
HEALTHCHECK_TEMPLATE_PATH = (
    REPO_ROOT / "ansible" / "roles" / "agent_host" / "templates" / "homelab-healthcheck.py.j2"
)

_RECLAIM_SPEC = importlib.util.spec_from_file_location("agy_hub_auto_reclaim", AUTO_RECLAIM_PATH)
assert _RECLAIM_SPEC is not None and _RECLAIM_SPEC.loader is not None
auto_reclaim = importlib.util.module_from_spec(_RECLAIM_SPEC)
sys.modules["agy_hub_auto_reclaim"] = auto_reclaim
_RECLAIM_SPEC.loader.exec_module(auto_reclaim)


def load_rendered_healthcheck(detached_warn_hours: int = 24) -> Any:
    """Render homelab-healthcheck.py.j2 in memory and import it as a module."""
    raw = HEALTHCHECK_TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "{{ agent_host_healthcheck_disk_paths | to_json }}": '["/", "/srv"]',
        "{{ agent_host_healthcheck_disk_warn_percent }}": "85",
        "{{ power_ac_adapter_name }}": "ACAD",
        "{{ power_battery_name }}": "BAT1",
        "{{ power_conservation_mode_path }}": "/tmp/nonexistent-conservation",
        "{{ agent_host_hub_keep_versions }}": "2",
        "{{ agent_host_hub_detached_warn_hours }}": str(detached_warn_hours),
        "{{ homelab_api_health_mirror_path }}": "/tmp/nonexistent-homelab-health/latest.json",
        "{{ ntfy_notify_script_path }}": "/tmp/nonexistent-notify",
        "{{ ntfy_topics.alerts }}": "alerts",
        "{{ server_hostname }}": "g580",
    }
    rendered = raw
    for placeholder, value in replacements.items():
        rendered = rendered.replace(placeholder, value)
    assert "{{" not in rendered and "}}" not in rendered, "Unreplaced Jinja2 expression found"

    module_name = f"homelab_healthcheck_test_{detached_warn_hours}"
    spec = importlib.util.spec_from_loader(module_name, loader=None)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    exec(compile(rendered, str(HEALTHCHECK_TEMPLATE_PATH), "exec"), module.__dict__)
    return module


class _MockConversationServer(http.server.ThreadingHTTPServer):
    """Local HTTP mock for product.v1.ConversationService."""

    def __init__(self, pages: dict[str, dict[str, Any]], expected_token: str, status_code: int = 200) -> None:
        self.pages = pages
        self.expected_token = expected_token
        self.status_code = status_code
        self.requests: list[dict[str, Any]] = []
        super().__init__(("127.0.0.1", 0), _MockConversationHandler)


class _MockConversationHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        server: _MockConversationServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        server.requests.append(
            {
                "path": self.path,
                "csrf": self.headers.get("x-antigravity-csrf-token"),
                "body": body,
            }
        )

        if server.status_code != 200:
            self.send_response(server.status_code)
            self.end_headers()
            self.wfile.write(b'{"error": "forced failure"}')
            return

        if self.headers.get("x-antigravity-csrf-token") != server.expected_token:
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b'{"error": "invalid csrf token"}')
            return

        if self.path != "/product.v1.ConversationService/ListConversations":
            self.send_response(404)
            self.end_headers()
            return

        token = body.get("pageToken", "")
        payload = server.pages.get(token, {"conversations": [], "nextPageToken": ""})
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class ProcStatParserTests(unittest.TestCase):
    def test_parses_comm_with_spaces_and_parentheses(self) -> None:
        # Field 22 (starttime) is index 19 after ')'.
        after_comm = ["S"] + ["0"] * 18 + ["2000"] + ["0"] * 5
        stat_line = f"12345 (language (server) v2) {' '.join(after_comm)}"
        age = auto_reclaim.parse_proc_stat_age_seconds(stat_line, uptime_seconds=100.0, clk_tck=100)
        self.assertEqual(age, 80.0)

        hc = load_rendered_healthcheck(24)
        self.assertEqual(hc.parse_proc_stat_age_seconds(stat_line, uptime_seconds=100.0, clk_tck=100), 80.0)

    def test_invalid_proc_stat_returns_none(self) -> None:
        self.assertIsNone(auto_reclaim.parse_proc_stat_age_seconds("bad", 100.0, 100))
        self.assertIsNone(auto_reclaim.parse_proc_stat_age_seconds("1 (x) S 0", 100.0, 100))
        self.assertIsNone(auto_reclaim.parse_proc_stat_age_seconds("1 (x) S " + "0 " * 20, 100.0, 0))


class AutoReclaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = dt.datetime(2026, 12, 18, 4, 30, 0, tzinfo=dt.timezone.utc)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.daemon_dir = Path(self.tmpdir.name) / "daemon"
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.reclaim_bin = Path(self.tmpdir.name) / "agy-hub-reclaim"
        self.reclaim_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.secret_token = "super-secret-csrf-token-12345"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _write_discovery(self, pid: int = 99999, port: int | None = 12345, token: str | None = None) -> None:
        payload: dict[str, Any] = {"pid": pid, "lsVersion": "2.41.1"}
        if port is not None:
            payload["httpPort"] = port
        if token is not None:
            payload["csrfToken"] = token
        (self.daemon_dir / "ls_test.json").write_text(json.dumps(payload), encoding="utf-8")

    @contextlib.contextmanager
    def _mock_server(self, pages: dict[str, dict[str, Any]], status_code: int = 200):
        srv = _MockConversationServer(pages, self.secret_token, status_code=status_code)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            srv.server_close()

    def test_noop_when_systemd_service_active(self) -> None:
        with (
            mock.patch.object(
                auto_reclaim,
                "get_service_state",
                return_value={"active_state": "active", "sub_state": "running", "main_pid": 111},
            ),
            mock.patch.object(auto_reclaim.subprocess, "run") as sub_run,
        ):
            rc, res = auto_reclaim.run_auto_reclaim(
                reclaim_bin=self.reclaim_bin,
                daemon_dir=self.daemon_dir,
                now_utc=self.now,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "noop")
        sub_run.assert_not_called()

    def test_skipped_when_no_live_process(self) -> None:
        self._write_discovery(pid=99999, port=12345, token=self.secret_token)
        with (
            mock.patch.object(
                auto_reclaim,
                "get_service_state",
                return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
            ),
            mock.patch.object(auto_reclaim, "is_pid_alive", return_value=False),
        ):
            rc, res = auto_reclaim.run_auto_reclaim(
                reclaim_bin=self.reclaim_bin,
                daemon_dir=self.daemon_dir,
                now_utc=self.now,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "skipped")

    def test_deferred_when_detached_process_too_young(self) -> None:
        self._write_discovery(pid=4242, port=12345, token=self.secret_token)
        with (
            mock.patch.object(
                auto_reclaim,
                "get_service_state",
                return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
            ),
            mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
            mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=300.0),
        ):
            rc, res = auto_reclaim.run_auto_reclaim(
                min_idle_minutes=15,
                reclaim_bin=self.reclaim_bin,
                daemon_dir=self.daemon_dir,
                now_utc=self.now,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "deferred")
        self.assertIn("recently", res["reason"])

    def test_deferred_when_busy_conversation_on_second_page(self) -> None:
        old_ts = "2026-12-18T03:00:00Z"
        pages = {
            "": {
                "conversations": [
                    {"id": "c1", "state": {"runState": "RUN_STATE_IDLE", "updateTime": old_ts}},
                ],
                "nextPageToken": "page2",
            },
            "page2": {
                "conversations": [
                    {"id": "c2", "state": {"runState": "RUN_STATE_RUNNING", "updateTime": old_ts}},
                ],
                "nextPageToken": "",
            },
        }
        with self._mock_server(pages) as srv:
            self._write_discovery(pid=4242, port=srv.server_address[1], token=self.secret_token)
            with (
                mock.patch.object(
                    auto_reclaim,
                    "get_service_state",
                    return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
                ),
                mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
                mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
                mock.patch.object(auto_reclaim.subprocess, "run") as sub_run,
            ):
                rc, res = auto_reclaim.run_auto_reclaim(
                    min_idle_minutes=15,
                    reclaim_bin=self.reclaim_bin,
                    daemon_dir=self.daemon_dir,
                    now_utc=self.now,
                )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "deferred")
        self.assertEqual(res["busy_count"], 1)
        self.assertEqual(res["checked_conversations"], 2)
        sub_run.assert_not_called()

    def test_deferred_on_cancelling_or_unknown_run_state(self) -> None:
        old_ts = "2026-12-18T03:00:00Z"
        for run_state in ("RUN_STATE_CANCELLING", "RUN_STATE_UNSPECIFIED", ""):
            pages = {
                "": {
                    "conversations": [
                        {"id": "c1", "state": {"runState": run_state, "updateTime": old_ts}},
                    ],
                    "nextPageToken": "",
                }
            }
            with self._mock_server(pages) as srv:
                self._write_discovery(pid=4242, port=srv.server_address[1], token=self.secret_token)
                with (
                    mock.patch.object(
                        auto_reclaim,
                        "get_service_state",
                        return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
                    ),
                    mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
                    mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
                ):
                    rc, res = auto_reclaim.run_auto_reclaim(
                        min_idle_minutes=15,
                        reclaim_bin=self.reclaim_bin,
                        daemon_dir=self.daemon_dir,
                        now_utc=self.now,
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(res["status"], "deferred")

    def test_deferred_when_idle_but_recently_updated(self) -> None:
        recent_ts = "2026-12-18T04:20:00Z"  # 10 min before 04:30
        pages = {
            "": {
                "conversations": [
                    {"id": "c1", "state": {"runState": "RUN_STATE_IDLE", "updateTime": recent_ts}},
                ],
                "nextPageToken": "",
            }
        }
        with self._mock_server(pages) as srv:
            self._write_discovery(pid=4242, port=srv.server_address[1], token=self.secret_token)
            with (
                mock.patch.object(
                    auto_reclaim,
                    "get_service_state",
                    return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
                ),
                mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
                mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
            ):
                rc, res = auto_reclaim.run_auto_reclaim(
                    min_idle_minutes=15,
                    reclaim_bin=self.reclaim_bin,
                    daemon_dir=self.daemon_dir,
                    now_utc=self.now,
                )
        self.assertEqual(rc, 0)
        self.assertEqual(res["status"], "deferred")

    def test_fail_closed_on_api_error_or_missing_token(self) -> None:
        # Case 1: missing csrfToken
        self._write_discovery(pid=4242, port=12345, token=None)
        with (
            mock.patch.object(
                auto_reclaim,
                "get_service_state",
                return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
            ),
            mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
            mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
            mock.patch.object(auto_reclaim.subprocess, "run") as sub_run,
        ):
            rc, res = auto_reclaim.run_auto_reclaim(
                reclaim_bin=self.reclaim_bin,
                daemon_dir=self.daemon_dir,
                now_utc=self.now,
            )
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "error")
        sub_run.assert_not_called()

        # Case 2: HTTP 500 from ConversationService
        with self._mock_server({}, status_code=500) as srv:
            self._write_discovery(pid=4242, port=srv.server_address[1], token=self.secret_token)
            with (
                mock.patch.object(
                    auto_reclaim,
                    "get_service_state",
                    return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
                ),
                mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
                mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
                mock.patch.object(auto_reclaim.subprocess, "run") as sub_run,
            ):
                rc, res = auto_reclaim.run_auto_reclaim(
                    reclaim_bin=self.reclaim_bin,
                    daemon_dir=self.daemon_dir,
                    now_utc=self.now,
                )
        self.assertEqual(rc, 1)
        self.assertEqual(res["status"], "error")
        sub_run.assert_not_called()

    def test_dry_run_and_reclaim_when_idle_and_no_token_leak(self) -> None:
        old_ts = "2026-12-18T03:00:00Z"
        pages = {
            "": {
                "conversations": [
                    {"id": "c1", "state": {"runState": "RUN_STATE_IDLE", "updateTime": old_ts}},
                ],
                "nextPageToken": "",
            }
        }
        with self._mock_server(pages) as srv:
            self._write_discovery(pid=4242, port=srv.server_address[1], token=self.secret_token)
            with (
                mock.patch.object(
                    auto_reclaim,
                    "get_service_state",
                    return_value={"active_state": "inactive", "sub_state": "dead", "main_pid": 0},
                ),
                mock.patch.object(auto_reclaim, "is_pid_alive", return_value=True),
                mock.patch.object(auto_reclaim, "get_process_age_seconds", return_value=3600.0),
            ):
                # Dry run via CLI main() to verify stdout JSON and zero token leak.
                stdout = io.StringIO()
                with (
                    mock.patch.object(
                        sys,
                        "argv",
                        [
                            "agy-hub-auto-reclaim",
                            "--dry-run",
                            "--json",
                            "--daemon-dir",
                            str(self.daemon_dir),
                            "--reclaim-bin",
                            str(self.reclaim_bin),
                        ],
                    ),
                    mock.patch.object(auto_reclaim.subprocess, "run") as sub_run,
                    contextlib.redirect_stdout(stdout),
                ):
                    rc_dry = auto_reclaim.main()
                self.assertEqual(rc_dry, 0)
                sub_run.assert_not_called()
                out_text = stdout.getvalue()
                self.assertNotIn(self.secret_token, out_text)
                self.assertEqual(json.loads(out_text)["status"], "dry-run")

                # Real reclaim succeeds
                with mock.patch.object(
                    auto_reclaim.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout="reclaimed", stderr=""),
                ) as sub_run:
                    rc_ok, res_ok = auto_reclaim.run_auto_reclaim(
                        dry_run=False,
                        min_idle_minutes=15,
                        reclaim_bin=self.reclaim_bin,
                        daemon_dir=self.daemon_dir,
                        now_utc=self.now,
                    )
                self.assertEqual(rc_ok, 0)
                self.assertEqual(res_ok["status"], "reclaimed")
                sub_run.assert_called_once_with(
                    [str(self.reclaim_bin), "--force"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertNotIn(self.secret_token, json.dumps(res_ok))

                # Real reclaim failure propagates rc=1
                with mock.patch.object(
                    auto_reclaim.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="reclaim error"),
                ):
                    rc_fail, res_fail = auto_reclaim.run_auto_reclaim(
                        dry_run=False,
                        min_idle_minutes=15,
                        reclaim_bin=self.reclaim_bin,
                        daemon_dir=self.daemon_dir,
                        now_utc=self.now,
                    )
                self.assertEqual(rc_fail, 1)
                self.assertEqual(res_fail["status"], "error")


class HealthcheckGraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.daemon_dir = Path(self.tmpdir.name) / "daemon"
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.hub_bin_dir = Path(self.tmpdir.name) / "bin"
        self.hub_bin_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _write_daemon(self, pid: int = 2178135, version: str = "2.41.1") -> None:
        (self.daemon_dir / "ls_test.json").write_text(
            json.dumps({"pid": pid, "lsVersion": version, "httpPort": 35453}),
            encoding="utf-8",
        )

    def _run_hc(
        self,
        hc: Any,
        *,
        active_state: str,
        main_pid: int,
        pid_alive: bool,
        age_seconds: float | None,
    ) -> tuple[list[str], dict[str, Any]]:
        warnings: list[str] = []
        svc_output = f"ActiveState={active_state}\nSubState=running\nMainPID={main_pid}\nMemoryCurrent=104857600"
        with (
            mock.patch.object(hc, "DAEMON_DIR", self.daemon_dir),
            mock.patch.object(hc, "HUB_BIN_DIR", self.hub_bin_dir),
            mock.patch.object(hc, "run_cmd", return_value=(0, svc_output, "")),
            mock.patch.object(hc, "is_pid_alive", return_value=pid_alive),
            mock.patch.object(hc, "get_process_age_seconds", return_value=age_seconds),
        ):
            result = hc.check_antigravity_hub(warnings, dry_run=True, no_prune=True)
        return warnings, result

    def test_detached_within_24h_grace_produces_no_warnings(self) -> None:
        hc = load_rendered_healthcheck(24)
        self._write_daemon(pid=2178135)
        warnings, result = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=True,
            age_seconds=10 * 3600,
        )
        self.assertEqual(warnings, [])
        self.assertEqual(result["mode"], "detached")
        self.assertTrue(result["detached_within_grace"])
        self.assertEqual(result["detached_age_hours"], 10.0)
        self.assertEqual(result["detached_warn_after_hours"], 24)

    def test_detached_over_24h_produces_deterministic_warning_for_ntfy_dedup(self) -> None:
        hc = load_rendered_healthcheck(24)
        self._write_daemon(pid=2178135)
        warnings_25h, res_25h = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=True,
            age_seconds=25 * 3600,
        )
        warnings_31h, res_31h = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=True,
            age_seconds=31 * 3600,
        )
        self.assertEqual(len(warnings_25h), 1)
        self.assertEqual(warnings_25h, warnings_31h)
        self.assertFalse(res_25h["detached_within_grace"])
        self.assertFalse(res_31h["detached_within_grace"])
        self.assertIn("over 24h", warnings_25h[0])

    def test_detached_unreadable_proc_fails_safe_with_warning(self) -> None:
        hc = load_rendered_healthcheck(24)
        self._write_daemon(pid=2178135)
        warnings, result = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=True,
            age_seconds=None,
        )
        self.assertEqual(len(warnings), 1)
        self.assertFalse(result["detached_within_grace"])
        self.assertIsNone(result["detached_age_hours"])

    def test_detached_warn_hours_zero_warns_immediately(self) -> None:
        hc = load_rendered_healthcheck(0)
        self._write_daemon(pid=2178135)
        warnings, result = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=True,
            age_seconds=60,
        )
        self.assertEqual(len(warnings), 1)
        self.assertFalse(result["detached_within_grace"])
        self.assertIn("is running outside antigravity-hub.service", warnings[0])

    def test_stopped_warns_immediately_and_systemd_is_clean(self) -> None:
        hc = load_rendered_healthcheck(24)
        self._write_daemon(pid=2178135)

        warnings_stopped, res_stopped = self._run_hc(
            hc,
            active_state="inactive",
            main_pid=0,
            pid_alive=False,
            age_seconds=None,
        )
        self.assertEqual(warnings_stopped, ["No live language_server process detected"])
        self.assertEqual(res_stopped["mode"], "stopped")

        warnings_systemd, res_systemd = self._run_hc(
            hc,
            active_state="active",
            main_pid=2178135,
            pid_alive=True,
            age_seconds=3600,
        )
        self.assertEqual(warnings_systemd, [])
        self.assertEqual(res_systemd["mode"], "systemd")
        self.assertIsNone(res_systemd["detached_within_grace"])


if __name__ == "__main__":
    unittest.main()
