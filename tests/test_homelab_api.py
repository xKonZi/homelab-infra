"""Unit and Unix-socket integration tests for homelab-api and Homepage templates."""

from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
HOMELAB_API_PATH = REPO_ROOT / "ansible" / "roles" / "homelab_api" / "files" / "homelab-api.py"
HOMEPAGE_TEMPLATES_DIR = REPO_ROOT / "ansible" / "roles" / "homepage" / "templates"

_SPEC = importlib.util.spec_from_file_location("homelab_api", HOMELAB_API_PATH)
assert _SPEC is not None and _SPEC.loader is not None
homelab_api = importlib.util.module_from_spec(_SPEC)
sys.modules["homelab_api"] = homelab_api
_SPEC.loader.exec_module(homelab_api)


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection over a local AF_UNIX socket."""

    def __init__(self, socket_path: Path, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class _MockNtfyServer(http.server.ThreadingHTTPServer):
    """Local HTTP mock for ntfy push endpoint."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.event = threading.Event()
        super().__init__(("127.0.0.1", 0), _MockNtfyHandler)


class _MockNtfyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:  # noqa: N802
        srv: _MockNtfyServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        srv.requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "title": self.headers.get("Title"),
                "tags": self.headers.get("Tags"),
                "body": body,
            }
        )
        srv.event.set()
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class HomelabApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="hapi-")
        self.tmp_path = Path(self.tmpdir.name)
        self.sock_path = self.tmp_path / "api.sock"
        self.mirror_path = self.tmp_path / "latest.json"
        self.tokens_mirror_path = self.tmp_path / "tokens.json"
        self.api_token = "test-bearer-token-0123456789abcdef"
        self.ntfy_token = "tk_testntfytoken0123456789abcdefg"
        self.arch_mac = "AA:BB:CC:DD:EE:FF"

        self.ntfy_srv = _MockNtfyServer()
        self.ntfy_thread = threading.Thread(target=self.ntfy_srv.serve_forever, daemon=True)
        self.ntfy_thread.start()

        self.config: dict[str, Any] = {
            "socket_path": self.sock_path,
            "api_token": self.api_token,
            "arch_pc_mac": self.arch_mac,
            "arch_pc_broadcast_ip": "192.168.10.255",
            "arch_pc_wol_port": 9,
            "arch_pc_tailscale_host": "xkonzi-pc",
            "health_mirror_path": self.mirror_path,
            "tokens_mirror_path": self.tokens_mirror_path,
            "ntfy_base_url": f"http://127.0.0.1:{self.ntfy_srv.server_address[1]}",
            "ntfy_topic": "jobs",
            "ntfy_token": self.ntfy_token,
            "wol_watch_timeout": 0.4,
            "wol_wait_timeout": 0.5,
            "wol_poll_interval": 0.03,
        }
        self.api_state = homelab_api.ApiState(self.config)
        self.server = homelab_api.ThreadingUnixStreamServer(
            str(self.sock_path),
            homelab_api.make_handler(self.api_state),
        )
        os.chmod(self.sock_path, 0o666)
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.ntfy_srv.shutdown()
        self.ntfy_srv.server_close()
        self.tmpdir.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
    ) -> tuple[int, str, str]:
        conn = _UnixHTTPConnection(self.sock_path)
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        ctype = resp.getheader("Content-Type", "")
        conn.close()
        return resp.status, ctype, body

    def _assert_no_secrets(self, text: str) -> None:
        for secret in (self.arch_mac, self.arch_mac.lower(), self.api_token, self.ntfy_token):
            self.assertNotIn(secret, text)

    def test_health_and_routing_errors(self) -> None:
        status, ctype, body = self._request("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        self.assertEqual(json.loads(body), {"status": "ok"})

        status_txt, ctype_txt, body_txt = self._request("GET", "/v1/health?format=text")
        self.assertEqual(status_txt, 200)
        self.assertIn("text/plain", ctype_txt)
        self.assertEqual(body_txt.strip(), "homelab-api OK")

        self.assertEqual(self._request("GET", "/v1/unknown")[0], 404)
        self.assertEqual(self._request("POST", "/v1/health")[0], 405)
        self.assertEqual(self._request("POST", "/v1/tokens")[0], 405)
        self.assertEqual(self._request("GET", "/v1/arch-pc/wake")[0], 405)

    def test_protected_endpoints_require_valid_bearer_token(self) -> None:
        for method, path in (
            ("GET", "/v1/host/status"),
            ("GET", "/v1/tokens"),
            ("GET", "/v1/devices"),
            ("GET", "/v1/arch-pc/status"),
            ("POST", "/v1/arch-pc/wake"),
        ):
            status_missing, _, _ = self._request(method, path)
            self.assertEqual(status_missing, 401, f"{method} {path} should fail without token")

            status_wrong, _, _ = self._request(method, path, token="wrong-token")
            self.assertEqual(status_wrong, 401, f"{method} {path} should fail with bad token")

    def test_host_status_with_and_without_mirror(self) -> None:
        meminfo = self.tmp_path / "meminfo"
        meminfo.write_text("MemTotal:        8000000 kB\nMemAvailable:    6500000 kB\n", encoding="utf-8")
        uptime = self.tmp_path / "uptime"
        uptime.write_text("90061.5 12345.0\n", encoding="utf-8")
        ac_uevent = self.tmp_path / "ac_uevent"
        ac_uevent.write_text("POWER_SUPPLY_ONLINE=1\n", encoding="utf-8")
        bat_uevent = self.tmp_path / "bat_uevent"
        bat_uevent.write_text("POWER_SUPPLY_CAPACITY=58\nPOWER_SUPPLY_STATUS=Not charging\n", encoding="utf-8")

        fake_du = type("DU", (), {"total": 1000, "used": 210, "free": 790})()
        with (
            mock.patch.object(homelab_api, "MEMINFO_PATH", meminfo),
            mock.patch.object(homelab_api, "UPTIME_PATH", uptime),
            mock.patch.object(homelab_api, "AC_PATH", ac_uevent),
            mock.patch.object(homelab_api, "BAT_PATH", bat_uevent),
            mock.patch.object(homelab_api.shutil, "disk_usage", return_value=fake_du),
        ):
            # Missing mirror file -> safe fallback
            st_no_mirror, _, body_no_mirror = self._request("GET", "/v1/host/status", token=self.api_token)
            self.assertEqual(st_no_mirror, 200)
            data_missing = json.loads(body_no_mirror)
            self.assertEqual(data_missing["backup_summary"], "brak danych")
            self.assertEqual(data_missing["hub_mode"], "brak danych")
            self.assertEqual(data_missing["ups_summary"], "58% (AC)")
            self.assertEqual(data_missing["uptime_human"], "1d 1h")

            # Present mirror file
            self.mirror_path.write_text(
                json.dumps(
                    {
                        "backup": {"result": "success", "last_exit_timestamp": "Fri 2026-12-18 03:39:39 CET"},
                        "antigravity_hub": {"mode": "systemd"},
                    }
                ),
                encoding="utf-8",
            )
            st_ok, _, body_ok = self._request("GET", "/v1/host/status", token=self.api_token)
            self.assertEqual(st_ok, 200)
            data_ok = json.loads(body_ok)
            self.assertEqual(data_ok["backup_summary"], "OK (03:39)")
            self.assertEqual(data_ok["hub_mode"], "systemd")
            self.assertIn("/ 21%", data_ok["disk_summary"])

            st_txt, _, body_txt = self._request("GET", "/v1/host/status?format=text", token=self.api_token)
            self.assertEqual(st_txt, 200)
            self.assertIn("OK (03:39)", body_txt)
            self.assertIn("58% (AC)", body_txt)
            self._assert_no_secrets(body_ok + body_txt)

    def test_tokens_endpoint_with_and_without_mirror(self) -> None:
        # Missing mirror file -> safe 200 fallback
        st_missing, _, body_missing = self._request("GET", "/v1/tokens", token=self.api_token)
        self.assertEqual(st_missing, 200)
        data_missing = json.loads(body_missing)
        self.assertEqual(data_missing["status"], "no_data")
        self.assertFalse(data_missing["available"])
        self.assertEqual(data_missing["compact_5h"], "brak danych")
        self.assertEqual(data_missing["quota_summary"], "brak danych")

        st_missing_txt, _, body_missing_txt = self._request("GET", "/v1/tokens?format=text", token=self.api_token)
        self.assertEqual(st_missing_txt, 200)
        self.assertEqual(body_missing_txt.strip(), "Antigravity Tokeny: brak danych")

        # Corrupted JSON -> safe fallback
        self.tokens_mirror_path.write_text("{not-json", encoding="utf-8")
        st_bad, _, body_bad = self._request("GET", "/v1/tokens", token=self.api_token)
        self.assertEqual(st_bad, 200)
        self.assertFalse(json.loads(body_bad)["available"])

        # Valid mirror JSON including private prompt snippet that must NOT be exposed
        mirror_payload = {
            "schema_version": 1,
            "generated_at": "2026-12-21T18:28:32+01:00",
            "transcripts_scanned": 120,
            "summary": {
                "steps_5h": 50,
                "uncached_in_5h": 1170397,
                "cache_read_5h": 5572785,
                "output_5h": 83235,
                "cache_hit_pct_5h": 82.6,
                "summary_5h": "in 1.2M | out 83k | cache 82.6%",
                "steps_24h": 225,
                "uncached_in_24h": 6490261,
                "cache_read_24h": 24399630,
                "output_24h": 422496,
                "cache_hit_pct_24h": 79.0,
                "summary_24h": "in 6.5M | out 422k | cache 79.0%",
                "steps_7d": 1218,
                "uncached_in_7d": 22174145,
                "cache_read_7d": 149779062,
                "output_7d": 1901746,
                "cache_hit_pct_7d": 87.1,
                "cold_handoffs_7d": 35,
                "compactions_7d": 0,
                "cold_cache_5m_7d": 88,
                "summary_7d": "in 22.2M | out 1.9M | cache 87.1%",
                "quota_summary": "OK (szczegóły w JSON)",
            },
            "quota": {
                "available": True,
                "fetched_at": "2026-12-21T18:20:00+01:00",
                "summary": "OK (szczegóły w JSON)",
                "raw": {
                    "status": "SUCCESS",
                    "command": {
                        "name": "usage",
                        "data": {
                            "groups": [
                                {
                                    "name": "Gemini Models",
                                    "buckets": [
                                        {
                                            "id": "gemini-weekly",
                                            "window": "weekly",
                                            "remaining_fraction": 0.7912245988845825,
                                        },
                                        {
                                            "id": "gemini-5h",
                                            "window": "5h",
                                            "remaining_fraction": 0.9532756805419922,
                                        },
                                    ],
                                },
                                {
                                    "name": "Claude and GPT models",
                                    "buckets": [
                                        {
                                            "id": "3p-weekly",
                                            "window": "weekly",
                                            "remaining_fraction": 1,
                                        },
                                        {
                                            "id": "3p-5h",
                                            "window": "5h",
                                            "remaining_fraction": 1,
                                        },
                                    ],
                                },
                            ]
                        },
                    },
                },
            },
            "windows": {
                "7d": {
                    "top_conversations": [
                        {"conv_id": "abc12345", "label": "TOP_SECRET_PROMPT_LABEL"},
                    ]
                }
            },
        }
        self.tokens_mirror_path.write_text(json.dumps(mirror_payload), encoding="utf-8")

        st_ok, _, body_ok = self._request("GET", "/v1/tokens", token=self.api_token)
        self.assertEqual(st_ok, 200)
        self.assertNotIn("TOP_SECRET_PROMPT_LABEL", body_ok)
        self.assertNotIn("top_conversations", body_ok)
        self.assertNotIn("windows", body_ok)
        data_ok = json.loads(body_ok)
        self.assertEqual(data_ok["status"], "ok")
        self.assertTrue(data_ok["available"])
        self.assertEqual(data_ok["transcripts_scanned"], 120)
        self.assertEqual(data_ok["compact_5h"], "1.2M / 83k")
        self.assertEqual(data_ok["compact_24h"], "6.5M / 422k")
        self.assertEqual(data_ok["compact_7d"], "22.2M / 1.9M")
        self.assertEqual(data_ok["cache_hit_label_7d"], "87.1%")
        self.assertEqual(data_ok["quota_summary"], "5h: 95% | 7d: 79%")
        self.assertEqual(data_ok["quota_gemini_5h_pct"], 95)
        self.assertEqual(data_ok["quota_gemini_7d_pct"], 79)
        self.assertEqual(data_ok["quota_3p_5h_pct"], 100)
        self.assertEqual(data_ok["quota_3p_7d_pct"], 100)
        self.assertEqual(data_ok["quota_3p_summary"], "5h: 100% | 7d: 100%")
        self.assertTrue(data_ok["quota_available"])
        self.assertNotIn("remaining_fraction", body_ok)
        self.assertNotEqual(data_ok["updated_human"], "brak danych")
        self.assertIsInstance(data_ok["age_seconds"], int)

        st_txt, _, body_txt = self._request("GET", "/v1/tokens?format=text", token=self.api_token)
        self.assertEqual(st_txt, 200)
        self.assertIn("Antigravity (", body_txt)
        self.assertIn("5h: in 1.2M | out 83k | cache 82.6%", body_txt)
        self.assertIn("Quota: 5h: 95% | 7d: 79%", body_txt)
        self.assertNotIn("TOP_SECRET_PROMPT_LABEL", body_txt)
        self._assert_no_secrets(body_ok + body_txt)

    def test_devices_and_arch_pc_status_mapping(self) -> None:
        ts_payload = {
            "Self": {"HostName": "g580", "OS": "linux", "Online": True},
            "Peer": {
                "p1": {"HostName": "cudy-tr3000", "OS": "linux", "Online": True, "LastSeen": "0001-01-01T00:00:00Z"},
                "p2": {"HostName": "Galaxy S22+", "OS": "android", "Online": True, "LastSeen": "2026-12-18T06:50:00Z"},
                "p3": {"HostName": "Tab S10 Lite", "OS": "android", "Online": False, "LastSeen": "2026-12-18T07:00:00Z"},
                "p4": {"HostName": "xkonzi-pc", "OS": "linux", "Online": False, "LastSeen": "2026-12-17T22:05:59Z"},
            },
        }
        with mock.patch.object(homelab_api, "query_tailscale_status", return_value=ts_payload):
            st_dev, _, body_dev = self._request("GET", "/v1/devices", token=self.api_token)
            self.assertEqual(st_dev, 200)
            data = json.loads(body_dev)
            self.assertEqual(data["online_count"], 3)
            self.assertEqual(data["total_count"], 5)
            self.assertEqual(data["online_summary"], "3/5 online")
            self.assertEqual(data["g580_status"], "ONLINE")
            self.assertEqual(data["cudy_status"], "ONLINE")
            self.assertEqual(data["s22_status"], "ONLINE")
            self.assertEqual(data["tab_s10_status"], "OFFLINE")
            self.assertEqual(data["arch_pc_status"], "OFFLINE")

            st_pc, _, body_pc = self._request("GET", "/v1/arch-pc/status", token=self.api_token)
            self.assertEqual(st_pc, 200)
            pc_data = json.loads(body_pc)
            self.assertFalse(pc_data["online"])
            self.assertEqual(pc_data["status_label"], "OFFLINE")
            self.assertEqual(pc_data["last_seen"], "2026-12-17 23:05")

            st_txt, _, body_txt = self._request("GET", "/v1/devices?format=text", token=self.api_token)
            self.assertEqual(st_txt, 200)
            self.assertIn("Tailscale: 3/5 online", body_txt)
            self._assert_no_secrets(body_dev + body_pc + body_txt)

    def test_wake_magic_packet_fast_mode_ntfy_and_single_flight(self) -> None:
        self.api_state.config["wol_watch_timeout"] = 2.0
        sent_packets: list[tuple[bytes, tuple[str, int]]] = []

        class _FakeSocket:
            def __enter__(self) -> "_FakeSocket":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def setsockopt(self, level: int, optname: int, value: int) -> None:
                return None

            def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
                sent_packets.append((data, addr))
                return len(data)

        expected_packet = b"\xff" * 6 + bytes.fromhex("AABBCCDDEEFF") * 16
        self.assertEqual(len(expected_packet), 102)

        poll_calls = 0
        poll_started = threading.Event()
        allow_finish = threading.Event()

        def _ts_transition() -> dict[str, Any]:
            nonlocal poll_calls
            poll_calls += 1
            if poll_calls == 1:
                poll_started.set()
                allow_finish.wait(timeout=2.0)
            return {
                "Self": {"HostName": "g580", "OS": "linux", "Online": True},
                "Peer": {
                    "p4": {"HostName": "xkonzi-pc", "OS": "linux", "Online": poll_calls >= 2},
                },
            }

        real_socket = socket.socket

        def _socket_factory(family: int = socket.AF_INET, type_: int = socket.SOCK_STREAM, *args: Any, **kwargs: Any) -> Any:
            if family == socket.AF_INET and type_ == socket.SOCK_DGRAM:
                return _FakeSocket()
            return real_socket(family, type_, *args, **kwargs)

        with (
            mock.patch.object(homelab_api.socket, "socket", side_effect=_socket_factory),
            mock.patch.object(homelab_api, "query_tailscale_status", side_effect=_ts_transition),
        ):
            st1, _, body1 = self._request("POST", "/v1/arch-pc/wake", token=self.api_token)
            self.assertEqual(st1, 202)
            self.assertTrue(json.loads(body1)["watching_online"])
            self.assertTrue(poll_started.wait(timeout=2.0))

            st2, _, body2 = self._request("POST", "/v1/arch-pc/wake", token=self.api_token)
            self.assertEqual(st2, 202)
            self.assertFalse(json.loads(body2)["watching_online"])

            allow_finish.set()
            self.assertTrue(self.ntfy_srv.event.wait(timeout=2.0))
            time.sleep(0.05)

        self.assertEqual(len(sent_packets), 6)  # 3 packets per POST request
        for pkt, addr in sent_packets:
            self.assertEqual(pkt, expected_packet)
            self.assertEqual(addr, ("192.168.10.255", 9))

        self.assertEqual(len(self.ntfy_srv.requests), 1)
        ntfy_req = self.ntfy_srv.requests[0]
        self.assertEqual(ntfy_req["path"], "/jobs")
        self.assertEqual(ntfy_req["auth"], f"Bearer {self.ntfy_token}")
        self.assertEqual(ntfy_req["title"], "Arch PC online")
        self._assert_no_secrets(body1 + body2 + ntfy_req["body"])

    def test_wake_background_timeout_and_sync_wait_mode(self) -> None:
        class _FakeSocket:
            def __enter__(self) -> "_FakeSocket":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def setsockopt(self, level: int, optname: int, value: int) -> None:
                return None

            def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
                return len(data)

        real_socket = socket.socket

        def _socket_factory(family: int = socket.AF_INET, type_: int = socket.SOCK_STREAM, *args: Any, **kwargs: Any) -> Any:
            if family == socket.AF_INET and type_ == socket.SOCK_DGRAM:
                return _FakeSocket()
            return real_socket(family, type_, *args, **kwargs)

        # Case 1: fast mode times out offline -> sends offline notification
        offline_ts = {
            "Self": {"HostName": "g580", "OS": "linux", "Online": True},
            "Peer": {"p4": {"HostName": "xkonzi-pc", "OS": "linux", "Online": False}},
        }
        with (
            mock.patch.object(homelab_api.socket, "socket", side_effect=_socket_factory),
            mock.patch.object(homelab_api, "query_tailscale_status", return_value=offline_ts),
        ):
            st, _, body = self._request("POST", "/v1/arch-pc/wake?format=text", token=self.api_token)
            self.assertEqual(st, 202)
            self.assertEqual(body.strip(), "Wysłano WoL do Arch PC")
            self.assertTrue(self.ntfy_srv.event.wait(timeout=2.0))
        self.assertEqual(self.ntfy_srv.requests[0]["title"], "Arch PC offline")

        # Case 2: wait=true transitions offline -> online and returns 200 without sending ntfy
        self.ntfy_srv.requests.clear()
        calls = 0

        def _wait_ts() -> dict[str, Any]:
            nonlocal calls
            calls += 1
            return {
                "Self": {"HostName": "g580", "OS": "linux", "Online": True},
                "Peer": {"p4": {"HostName": "xkonzi-pc", "OS": "linux", "Online": calls >= 2}},
            }

        with (
            mock.patch.object(homelab_api.socket, "socket", side_effect=_socket_factory),
            mock.patch.object(homelab_api, "query_tailscale_status", side_effect=_wait_ts),
        ):
            st_w, _, body_w = self._request("POST", "/v1/arch-pc/wake?wait=true&format=text", token=self.api_token)
        self.assertEqual(st_w, 200)
        self.assertIn("Arch PC online", body_w)
        self.assertEqual(self.ntfy_srv.requests, [])
        self._assert_no_secrets(body_w)


class HomepageTemplateTests(unittest.TestCase):
    def test_rendered_homepage_yaml_templates_are_valid_and_preserve_env_vars(self) -> None:
        vars_path = REPO_ROOT / "ansible" / "inventory" / "group_vars" / "all" / "vars.yml"
        all_vars = yaml.safe_load(vars_path.read_text(encoding="utf-8"))
        caddy_port = str(all_vars["homelab_api_internal_caddy_port"])

        for name in ("settings.yaml.j2", "widgets.yaml.j2", "services.yaml.j2", "bookmarks.yaml.j2"):
            raw = (HOMEPAGE_TEMPLATES_DIR / name).read_text(encoding="utf-8")
            rendered = raw.replace("{{ homelab_api_internal_caddy_port }}", caddy_port)
            rendered = re.sub(r"\{%\s*if [^%]+%\}\n?", "", rendered)
            rendered = re.sub(r"\{%\s*endif\s*%\}\n?", "", rendered)
            rendered = rendered.replace("{% raw %}", "").replace("{% endraw %}", "")
            parsed = yaml.safe_load(rendered)
            self.assertIsNotNone(parsed, f"{name} rendered to empty YAML")

            if name == "services.yaml.j2":
                self.assertIn("{{HOMEPAGE_VAR_API_TOKEN}}", rendered)
                self.assertIn("{{HOMEPAGE_VAR_VIKUNJA_TOKEN}}", rendered)
                self.assertIn("enableTaskList: false", rendered)
                self.assertIn("/v1/tokens", rendered)
                for field in ("compact_5h", "compact_24h", "cache_hit_label_7d", "quota_summary"):
                    self.assertIn(f"field: {field}", rendered)

            if name == "settings.yaml.j2":
                self.assertIn("AI", parsed["layout"])
                self.assertNotIn("theme", parsed)
                self.assertEqual(parsed["background"]["image"], "/images/wallpaper.jpg")

            if name == "widgets.yaml.j2":
                self.assertIn("openmeteo", rendered)
                self.assertIn("provider: google", rendered)

        wallpaper_path = REPO_ROOT / "ansible" / "roles" / "homepage" / "files" / "wallpaper.jpg"
        self.assertTrue(wallpaper_path.is_file(), "Missing Homepage wallpaper.jpg")
        self.assertGreater(wallpaper_path.stat().st_size, 0, "Homepage wallpaper.jpg is empty")

    def test_lookout_twilight_theme_assets_css_and_tasks(self) -> None:
        svg_path = REPO_ROOT / "ansible" / "roles" / "homepage" / "files" / "lookout-twilight.svg"
        self.assertTrue(svg_path.is_file(), "Missing Homepage lookout-twilight.svg")
        svg_text = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(svg_text)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertEqual(root.attrib.get("preserveAspectRatio"), "xMidYMax slice")
        lantern_circle = next(
            (el for el in root.iter() if el.tag.endswith("circle") and el.attrib.get("class") == "lantern"),
            None,
        )
        self.assertIsNotNone(lantern_circle, "Missing .lantern circle in lookout-twilight.svg")
        self.assertGreaterEqual(float(lantern_circle.attrib["cy"]), 700.0)
        self.assertIn("@keyframes", svg_text)
        self.assertIn("prefers-reduced-motion", svg_text)
        for color in ("#17201d", "#eba94f", "#f3cf92", "#0e1312"):
            self.assertIn(color, svg_text)

        css_text = (HOMEPAGE_TEMPLATES_DIR / "custom.css.j2").read_text(encoding="utf-8")
        for token in (
            "--lt-bg: #0e1312",
            "--lt-card: #151d1b",
            "--lt-primary: #eba94f",
            "--lt-card-border:",
            "html.dark #background",
            "/images/lookout-twilight.svg",
            "html.dark #inner_wrapper",
            "backdrop-filter: none !important",
            "html.light #background",
            "/images/wallpaper.jpg",
            'html.dark .service-icon[aria-label="tailscale.png"] img',
        ):
            self.assertIn(token, css_text)

        tasks_path = REPO_ROOT / "ansible" / "roles" / "homepage" / "tasks" / "main.yml"
        tasks_data = yaml.safe_load(tasks_path.read_text(encoding="utf-8"))
        self.assertIsNotNone(tasks_data)
        wallpaper_task = next(
            task
            for block in tasks_data
            for task in block.get("block", [])
            if task.get("name") == "Deploy Homepage background wallpapers"
        )
        self.assertEqual(wallpaper_task["loop"], ["wallpaper.jpg", "lookout-twilight.svg"])
        self.assertEqual(wallpaper_task["notify"], "Recreate homepage container")

    def test_token_telemetry_units_and_modified_ansible_yaml(self) -> None:
        templates_dir = REPO_ROOT / "ansible" / "roles" / "agent_host" / "templates"
        service_tmpl = (templates_dir / "konzi-token-telemetry.service.j2").read_text(encoding="utf-8")
        timer_tmpl = (templates_dir / "konzi-token-telemetry.timer.j2").read_text(encoding="utf-8")
        self.assertIn("--with-quota --write-mirror", service_tmpl)
        self.assertIn("{{ homelab_api_tokens_mirror_path }}", service_tmpl)
        self.assertIn("Environment=KONZI_AGY_BIN={{ agent_host_agy_cli_bin_path }}", service_tmpl)
        self.assertIn("OnUnitActiveSec={{ agent_host_token_telemetry_interval }}", timer_tmpl)
        self.assertIn("Persistent=false", timer_tmpl)

        vars_data = yaml.safe_load(
            (REPO_ROOT / "ansible/inventory/group_vars/all/vars.yml").read_text(encoding="utf-8")
        )
        self.assertIsNotNone(vars_data)
        self.assertIn("agent_host_agy_cli_libexec_dir", vars_data)
        self.assertIn("agent_host_agy_cli_raw_bin_path", vars_data)
        self.assertIn("agent_host_agy_cli_home_dir", vars_data)
        excludes = vars_data["backup_exclude_patterns"]
        for suffix in (
            "agy-cli-home/.cache",
            "agy-cli-home/.gemini/antigravity-cli/cache",
            "agy-cli-home/.gemini/antigravity-cli/crashes",
            "agy-cli-home/.gemini/antigravity-cli/updater",
        ):
            self.assertTrue(any(suffix in entry for entry in excludes), f"Missing backup exclude: {suffix}")

        tasks_data = yaml.safe_load(
            (REPO_ROOT / "ansible/roles/agent_host/tasks/main.yml").read_text(encoding="utf-8")
        )
        self.assertIsNotNone(tasks_data)
        task_names = [task["name"] for block in tasks_data for task in block.get("block", [])]
        for expected_name in (
            "Ensure isolated Antigravity CLI directories exist",
            "Check if raw Antigravity CLI (agy) binary is installed",
            "Install raw Antigravity CLI (agy) binary into isolated libexec directory",
            "Deploy isolated Antigravity CLI wrapper",
        ):
            self.assertIn(expected_name, task_names)

    def test_agy_wrapper_template_isolates_environment_and_creates_symlink(self) -> None:
        template_path = REPO_ROOT / "ansible" / "roles" / "agent_host" / "templates" / "agy-wrapper.sh.j2"
        raw_template = template_path.read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix="agy-wrap-") as tmpdir:
            tmp = Path(tmpdir)
            isolated_home = tmp / "isolated-home"
            raw_bin = tmp / "libexec" / "agy"
            wrapper = tmp / "bin" / "agy"
            wrapper.parent.mkdir(parents=True)

            rendered = raw_template.replace("{{ agent_host_agy_cli_home_dir }}", str(isolated_home))
            rendered = rendered.replace("{{ agent_host_agy_cli_raw_bin_path }}", str(raw_bin))
            wrapper.write_text(rendered, encoding="utf-8")
            wrapper.chmod(0o700)

            syntax = subprocess.run(["bash", "-n", str(wrapper)], capture_output=True, text=True, check=False)
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

            # Missing raw binary fails fast with exit 127.
            missing = subprocess.run([str(wrapper), "usage", "--json"], capture_output=True, text=True, check=False)
            self.assertEqual(missing.returncode, 127)
            self.assertIn("not found or not executable", missing.stderr)

            # Seed stub binary and unified token file to test env isolation + symlink self-heal.
            raw_bin.parent.mkdir(parents=True)
            raw_bin.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "keys = ('HOME', 'ANTIGRAVITY_GEMINI_DIR', 'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', "
                "'XDG_DATA_HOME', 'XDG_STATE_HOME', 'AGY_CLI_DISABLE_AUTO_UPDATE', "
                "'AGY_CLI_FORCE_FILE_TOKEN_STORAGE', 'DBUS_SESSION_BUS_ADDRESS')\n"
                "print(json.dumps({'env': {k: os.environ.get(k) for k in keys}, 'args': sys.argv[1:]}))\n",
                encoding="utf-8",
            )
            raw_bin.chmod(0o700)

            cli_data = isolated_home / ".gemini" / "antigravity-cli"
            cli_data.mkdir(parents=True)
            (cli_data / "antigravity-oauth-token-unified").write_text("dummy", encoding="utf-8")

            parent_env = os.environ.copy()
            parent_env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
            proc = subprocess.run(
                [str(wrapper), "usage", "--json"],
                env=parent_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["args"], ["usage", "--json"])
            self.assertEqual(out["env"]["HOME"], str(isolated_home))
            self.assertEqual(out["env"]["ANTIGRAVITY_GEMINI_DIR"], str(isolated_home / ".gemini"))
            self.assertEqual(out["env"]["XDG_CONFIG_HOME"], str(isolated_home / ".config"))
            self.assertEqual(out["env"]["XDG_CACHE_HOME"], str(isolated_home / ".cache"))
            self.assertEqual(out["env"]["XDG_DATA_HOME"], str(isolated_home / ".local" / "share"))
            self.assertEqual(out["env"]["XDG_STATE_HOME"], str(isolated_home / ".local" / "state"))
            self.assertEqual(out["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")
            self.assertEqual(out["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1")
            self.assertIsNone(out["env"]["DBUS_SESSION_BUS_ADDRESS"])

            token_link = cli_data / "antigravity-oauth-token"
            self.assertTrue(token_link.is_symlink())
            self.assertEqual(os.readlink(token_link), "antigravity-oauth-token-unified")

    def test_all_required_readonly_skeleton_templates_exist(self) -> None:
        required_templates = (
            "settings.yaml.j2",
            "widgets.yaml.j2",
            "services.yaml.j2",
            "bookmarks.yaml.j2",
            "docker.yaml.j2",
            "kubernetes.yaml.j2",
            "proxmox.yaml.j2",
            "custom.css.j2",
            "custom.js.j2",
        )
        for name in required_templates:
            self.assertTrue((HOMEPAGE_TEMPLATES_DIR / name).is_file(), f"Missing Homepage template: {name}")

        for name in ("docker.yaml.j2", "kubernetes.yaml.j2", "proxmox.yaml.j2"):
            raw = (HOMEPAGE_TEMPLATES_DIR / name).read_text(encoding="utf-8")
            # Ensure YAML parses cleanly without errors (comments-only document parses to None).
            self.assertIsNone(yaml.safe_load(raw), f"Expected disabled skeleton {name} to have no active config keys")


if __name__ == "__main__":
    unittest.main()
