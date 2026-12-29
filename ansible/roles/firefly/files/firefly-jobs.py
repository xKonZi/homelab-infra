#!/usr/bin/env python3
"""Host-side 0-token job runner for Firefly III daily scheduled cron.

Runs on the homelab host via systemd timer (`firefly-cron.timer`):
- `cron`: calls GET <FIREFLY_BASE_URL>/api/v1/cron/<FIREFLY_STATIC_CRON_TOKEN>
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

RETRY_DELAYS_SECONDS: tuple[float, ...] = (2.0, 5.0)
TRANSIENT_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EAGAIN,
        errno.ECONNABORTED,
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.ETIMEDOUT,
    }
)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a simple KEY=VALUE environment file."""
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        env[key] = value
    return env


def load_config(env_file: Path) -> dict[str, str]:
    """Load config from env file overlaid with non-empty process env vars."""
    cfg = parse_env_file(env_file)
    keys = (
        "FIREFLY_BASE_URL",
        "FIREFLY_STATIC_CRON_TOKEN",
        "FIREFLY_JOBS_STATE_DIR",
        "HOMELAB_NOTIFY_BIN",
        "FIREFLY_NTFY_ALERTS_TOPIC",
    )
    for key in keys:
        if key in os.environ and os.environ[key] != "":
            cfg[key] = os.environ[key]
    return cfg


def redact_secrets(text: str, secrets: list[str]) -> str:
    """Replace any configured secret values in logs or notifications."""
    out = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***REDACTED***")
    return out


def is_transient_transport_error(exc: BaseException) -> bool:
    """Return True only for pre-connect DNS/socket errors worth retrying."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, socket.gaierror):
            return True
        if isinstance(reason, OSError):
            return reason.errno in TRANSIENT_ERRNOS
        return False
    if isinstance(exc, socket.gaierror):
        return True
    if isinstance(exc, OSError):
        return exc.errno in TRANSIENT_ERRNOS
    return False


def http_request_with_retry(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 60.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[int, str]:
    """Perform HTTP request retrying only transient pre-connect transport errors."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    max_attempts = len(RETRY_DELAYS_SECONDS) + 1
    for attempt in range(1, max_attempts + 1):
        try:
            with opener(req, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                raw_body = resp.read()
                body = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
                return status, body
        except urllib.error.HTTPError as exc:
            raw_body = exc.read() if hasattr(exc, "read") else b""
            body = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
            return int(exc.code), body
        except Exception as exc:
            if attempt < max_attempts and is_transient_transport_error(exc):
                sleeper(RETRY_DELAYS_SECONDS[attempt - 1])
                continue
            raise
    raise RuntimeError("Unreachable retry loop exit")


def send_notify(
    notify_bin: str,
    topic: str,
    priority: str,
    tags: str,
    title: str,
    message: str,
    *,
    dry_run: bool = False,
) -> bool:
    """Send a push notification via homelab-notify; never raise on failure."""
    if dry_run:
        print(f"[DRY-RUN] ntfy topic={topic} priority={priority} title={title!r} msg={message!r}")
        return True
    if not notify_bin or not Path(notify_bin).is_file() or not os.access(notify_bin, os.X_OK):
        print(f"WARN: notify binary not executable: {notify_bin}", file=sys.stderr)
        return False
    try:
        subprocess.run(
            [notify_bin, "-t", topic, "-p", priority, "-g", tags, "-T", title, message],
            check=True,
            timeout=20,
        )
        return True
    except Exception as exc:
        print(f"WARN: failed to send ntfy notification: {exc}", file=sys.stderr)
        return False


def write_marker(path: Path, content: str) -> None:
    """Atomically write a marker file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def extract_error_detail(body: str) -> str:
    """Extract concise human-readable error message from JSON or plain text body."""
    stripped = body.strip()
    if not stripped:
        return "empty response body"
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return stripped[:240]
    if isinstance(parsed, dict):
        for key in ("error", "message", "detail"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:240]
    return stripped[:240]


def run_cron(
    cfg: dict[str, str],
    *,
    dry_run: bool = False,
    notify_on_error: bool = False,
    opener: Callable[..., Any] = urllib.request.urlopen,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Execute Firefly III scheduled cron endpoint."""
    base_url = cfg.get("FIREFLY_BASE_URL", "https://budget.home.konzi.dev").rstrip("/")
    token = cfg.get("FIREFLY_STATIC_CRON_TOKEN", "")
    state_dir = Path(cfg.get("FIREFLY_JOBS_STATE_DIR", "/var/lib/firefly-jobs"))
    notify_bin = cfg.get("HOMELAB_NOTIFY_BIN", "/usr/local/bin/homelab-notify")
    alerts_topic = cfg.get("FIREFLY_NTFY_ALERTS_TOPIC", "alerts")
    secrets = [token]

    if not token:
        print("ERROR: FIREFLY_STATIC_CRON_TOKEN is not configured.", file=sys.stderr)
        return 1

    url = f"{base_url}/api/v1/cron/{urllib.parse.quote(token, safe='')}"
    if dry_run:
        print(f"[DRY-RUN] GET {base_url}/api/v1/cron/***REDACTED***")
        return 0

    marker = state_dir / "cron-failed"
    try:
        status, body = http_request_with_retry(
            url,
            method="GET",
            headers={"Accept": "application/json"},
            timeout=60.0,
            opener=opener,
            sleeper=sleeper,
        )
    except Exception as exc:
        err_msg = redact_secrets(str(exc), secrets)
        print(f"ERROR: Firefly cron request failed: {err_msg}", file=sys.stderr)
        if notify_on_error:
            send_notify(
                notify_bin,
                alerts_topic,
                "high",
                "rotating_light,money_with_wings",
                "Firefly III cron failed",
                f"Błąd połączenia z cronem Firefly III: {err_msg}",
            )
            write_marker(marker, f"{datetime.now(timezone.utc).isoformat()} {err_msg}\n")
        return 1

    if status != 200:
        detail = redact_secrets(extract_error_detail(body), secrets)
        print(f"ERROR: Firefly cron returned HTTP {status}: {detail}", file=sys.stderr)
        if notify_on_error:
            send_notify(
                notify_bin,
                alerts_topic,
                "high",
                "rotating_light,money_with_wings",
                "Firefly III cron failed",
                f"Cron Firefly III zwrócił HTTP {status}: {detail}",
            )
            write_marker(marker, f"{datetime.now(timezone.utc).isoformat()} HTTP {status}: {detail}\n")
        return 1

    print("OK: Firefly III cron succeeded (HTTP 200).")
    if marker.is_file():
        if notify_on_error:
            send_notify(
                notify_bin,
                alerts_topic,
                "low",
                "white_check_mark,money_with_wings",
                "Firefly III cron recovered",
                "Cron Firefly III ponownie działa poprawnie (HTTP 200).",
            )
        marker.unlink(missing_ok=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Firefly III host cron runner")
    parser.add_argument("command", choices=("cron",), help="Job to execute")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path("/etc/firefly-jobs/env"),
        help="Path to KEY=VALUE environment file",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not perform HTTP calls or send ntfy alerts")
    parser.add_argument(
        "--notify-on-error",
        action="store_true",
        help="Send edge-triggered ntfy alerts and recovery notifications",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.env_file)
    return run_cron(cfg, dry_run=args.dry_run, notify_on_error=args.notify_on_error)


if __name__ == "__main__":
    raise SystemExit(main())
