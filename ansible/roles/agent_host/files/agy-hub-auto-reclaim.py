#!/usr/bin/env python3
# Managed by Ansible
"""Quiet-hours idle-aware auto-reclaim for detached Antigravity language_server."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MIN_IDLE_MINUTES = 15
DEFAULT_RECLAIM_BIN = Path.home() / ".local" / "bin" / "agy-hub-reclaim"
DEFAULT_DAEMON_DIR = Path.home() / ".gemini" / "antigravity" / "daemon"


def parse_key_values(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines from systemctl show output."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key.strip()] = value.strip()
    return result


def get_service_state() -> dict[str, Any]:
    """Return active state, sub-state, and MainPID for antigravity-hub.service."""
    try:
        proc = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                "antigravity-hub.service",
                "-p",
                "ActiveState,SubState,MainPID",
                "--no-pager",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        kv = parse_key_values(proc.stdout.strip()) if proc.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError):
        kv = {}

    main_pid_raw = kv.get("MainPID", "")
    return {
        "active_state": kv.get("ActiveState", "unknown"),
        "sub_state": kv.get("SubState", "unknown"),
        "main_pid": int(main_pid_raw) if main_pid_raw.isdigit() else 0,
    }


def is_pid_alive(pid: int) -> bool:
    """Check whether a process ID currently exists."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def discover_daemon(daemon_dir: Path = DEFAULT_DAEMON_DIR) -> dict[str, Any] | None:
    """Find the most recent live language_server discovery entry."""
    if not daemon_dir.is_dir():
        return None
    for json_path in sorted(
        daemon_dir.glob("ls_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0 and is_pid_alive(pid):
            http_port = data.get("httpPort")
            csrf_token = data.get("csrfToken")
            return {
                "pid": pid,
                "version": data.get("lsVersion"),
                "http_port": http_port if isinstance(http_port, int) and http_port > 0 else None,
                "csrf_token": csrf_token if isinstance(csrf_token, str) and csrf_token else None,
            }
    return None


def parse_proc_stat_age_seconds(
    stat_text: str,
    uptime_seconds: float,
    clk_tck: int,
) -> float | None:
    """Compute process age in seconds from /proc/<pid>/stat and /proc/uptime."""
    if clk_tck <= 0 or ")" not in stat_text:
        return None
    after_comm = stat_text.rsplit(")", 1)[1].split()
    if len(after_comm) <= 19:
        return None
    try:
        start_ticks = int(after_comm[19])
    except ValueError:
        return None
    if start_ticks < 0:
        return None
    return max(0.0, uptime_seconds - (start_ticks / float(clk_tck)))


def get_process_age_seconds(pid: int) -> float | None:
    """Read /proc/<pid>/stat and /proc/uptime to determine process age in seconds."""
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        uptime_text = Path("/proc/uptime").read_text(encoding="utf-8", errors="replace")
        uptime_seconds = float(uptime_text.split()[0])
        clk_tck = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
    return parse_proc_stat_age_seconds(stat_text, uptime_seconds, clk_tck)


def call_conversation_service(
    http_port: int,
    csrf_token: str,
    method: str,
    payload: dict[str, Any],
    timeout: int = 10,
) -> dict[str, Any]:
    """Call a Connect HTTP+JSON method on ConversationService."""
    url = f"http://127.0.0.1:{http_port}/product.v1.ConversationService/{method}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf_token,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def list_active_conversations(
    http_port: int,
    csrf_token: str,
    max_pages: int = 20,
) -> list[dict[str, Any]]:
    """Fetch all non-archived conversations via ConversationService.ListConversations."""
    conversations: list[dict[str, Any]] = []
    page_token = ""
    for _ in range(max_pages):
        req_payload: dict[str, Any] = {"pageSize": 100, "includeArchived": False}
        if page_token:
            req_payload["pageToken"] = page_token
        resp = call_conversation_service(
            http_port,
            csrf_token,
            "ListConversations",
            req_payload,
        )
        batch = resp.get("conversations") or []
        if not isinstance(batch, list):
            raise ValueError("Invalid conversations payload in ListConversations response")
        conversations.extend(batch)
        page_token = resp.get("nextPageToken") or ""
        if not page_token:
            return conversations
    raise RuntimeError("Exceeded max_pages while listing conversations")


def parse_rfc3339(ts: str) -> dt.datetime | None:
    """Parse RFC 3339 timestamp into an aware UTC datetime."""
    if not ts:
        return None
    normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def find_busy_conversations(
    conversations: list[dict[str, Any]],
    now_utc: dt.datetime,
    min_idle_minutes: int,
) -> list[str]:
    """Return reasons for conversations that must not be interrupted by reclaim."""
    cutoff = now_utc - dt.timedelta(minutes=max(0, min_idle_minutes))
    reasons: list[str] = []

    for conv in conversations:
        if not isinstance(conv, dict):
            reasons.append("invalid_conversation_entry")
            continue
        state = conv.get("state")
        if not isinstance(state, dict):
            reasons.append("missing_state")
            continue
        run_state = state.get("runState") or "UNKNOWN"
        if run_state != "RUN_STATE_IDLE":
            reasons.append(f"run_state:{run_state}")
            continue
        updated_at = parse_rfc3339(str(state.get("updateTime") or ""))
        if updated_at is None:
            reasons.append("unparseable_update_time")
        elif updated_at > cutoff:
            reasons.append("recent_update")

    return reasons


def sanitize_daemon_info(daemon: dict[str, Any] | None) -> dict[str, Any] | None:
    """Build a public daemon summary without exposing csrf_token."""
    if daemon is None:
        return None
    return {
        "pid": daemon.get("pid"),
        "version": daemon.get("version"),
        "http_port": daemon.get("http_port"),
    }


def run_auto_reclaim(
    *,
    dry_run: bool = False,
    min_idle_minutes: int = DEFAULT_MIN_IDLE_MINUTES,
    reclaim_bin: Path = DEFAULT_RECLAIM_BIN,
    daemon_dir: Path = DEFAULT_DAEMON_DIR,
    now_utc: dt.datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Evaluate hub state and reclaim detached language_server when safely idle."""
    current_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    service = get_service_state()

    if service.get("active_state") == "active":
        return 0, {
            "status": "noop",
            "reason": "antigravity-hub.service is already active",
            "service": service,
            "daemon": None,
        }

    daemon = discover_daemon(daemon_dir)
    if daemon is None:
        return 0, {
            "status": "skipped",
            "reason": "no detached language_server found",
            "service": service,
            "daemon": None,
        }

    public_daemon = sanitize_daemon_info(daemon)
    pid = int(daemon["pid"])
    age_seconds = get_process_age_seconds(pid)
    if age_seconds is not None and age_seconds < max(0, min_idle_minutes) * 60:
        return 0, {
            "status": "deferred",
            "reason": "detached process started recently",
            "service": service,
            "daemon": public_daemon,
            "detached_age_seconds": round(age_seconds, 1),
        }

    http_port = daemon.get("http_port")
    csrf_token = daemon.get("csrf_token")
    if not http_port or not csrf_token:
        return 1, {
            "status": "error",
            "reason": "missing http_port or csrf_token in daemon discovery file",
            "service": service,
            "daemon": public_daemon,
        }

    try:
        conversations = list_active_conversations(int(http_port), str(csrf_token))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError, RuntimeError) as exc:
        return 1, {
            "status": "error",
            "reason": f"ConversationService check failed: {exc}",
            "service": service,
            "daemon": public_daemon,
        }

    busy_reasons = find_busy_conversations(conversations, current_utc, min_idle_minutes)
    if busy_reasons:
        return 0, {
            "status": "deferred",
            "reason": f"{len(busy_reasons)} active or recently updated conversation(s)",
            "busy_count": len(busy_reasons),
            "checked_conversations": len(conversations),
            "service": service,
            "daemon": public_daemon,
        }

    if dry_run:
        return 0, {
            "status": "dry-run",
            "reason": "detached language_server is idle and eligible for reclaim",
            "checked_conversations": len(conversations),
            "service": service,
            "daemon": public_daemon,
        }

    try:
        proc = subprocess.run(
            [str(reclaim_bin), "--force"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, {
            "status": "error",
            "reason": f"failed to execute agy-hub-reclaim: {exc}",
            "checked_conversations": len(conversations),
            "service": service,
            "daemon": public_daemon,
        }

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        return 1, {
            "status": "error",
            "reason": f"agy-hub-reclaim failed: {detail}",
            "checked_conversations": len(conversations),
            "service": service,
            "daemon": public_daemon,
        }

    return 0, {
        "status": "reclaimed",
        "reason": "detached language_server reclaimed into antigravity-hub.service",
        "checked_conversations": len(conversations),
        "service": service,
        "daemon": public_daemon,
    }


def main() -> int:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(
        description="Safely reclaim detached language_server during quiet hours when idle.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Simulate without running agy-hub-reclaim")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    parser.add_argument(
        "--min-idle-minutes",
        type=int,
        default=DEFAULT_MIN_IDLE_MINUTES,
        help="Minimum idle window in minutes for conversations and process age",
    )
    parser.add_argument(
        "--reclaim-bin",
        type=Path,
        default=DEFAULT_RECLAIM_BIN,
        help="Path to agy-hub-reclaim executable",
    )
    parser.add_argument(
        "--daemon-dir",
        type=Path,
        default=DEFAULT_DAEMON_DIR,
        help="Path to Antigravity daemon discovery directory",
    )
    args = parser.parse_args()

    exit_code, result = run_auto_reclaim(
        dry_run=args.dry_run,
        min_idle_minutes=args.min_idle_minutes,
        reclaim_bin=args.reclaim_bin,
        daemon_dir=args.daemon_dir,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"status={result['status']} | reason={result['reason']}")

    if exit_code != 0:
        print(f"[ERROR] {result['reason']}", file=sys.stderr)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
