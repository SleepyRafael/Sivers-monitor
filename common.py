"""Shared HTTP, Telegram, and state helpers for the Sivers monitor."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
HISTORY_PATH = ROOT / "history.csv"
LONDON = ZoneInfo("Europe/London")
HTTP_TIMEOUT = 20
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_STATE: dict[str, Any] = {
    "fi_shorts": {"seeded": False, "sum_percent": None, "holders": {}},
    "fi_insiders": {"seeded": False, "seen": [], "latest": None},
    "sec_edgar": {"seeded": False, "seen": []},
    "tape_gate": {
        "last_implied": None,
        "last_sive": None,
        "armed": {
            "watch": False,
            "gate": False,
            "flush": False,
            "ceiling": False,
        },
        "last_eod": None,
        "snapshot": None,
        "rules": {
            "spring": {
                "armed": False,
                "sweep_date": None,
                "watch_alerted": None,
                "confirmed_alerted": None,
            },
            "waterfall_alerted": False,
            "deep_base": {
                "in_zone": False,
                "reversal_low": None,
                "hold_streak": 0,
                "last_alert_date": None,
                "weekly_warn_week": None,
            },
            "breakout": {
                "day1_date": None,
                "day2_pending": False,
                "day2_done_date": None,
            },
        },
    },
    "pr_wire": {"seeded": False, "seen": []},
}


def log(message: str) -> None:
    stamp = datetime.now(LONDON).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {message}", flush=True)


def london_now() -> datetime:
    return datetime.now(LONDON)


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return json.loads(json.dumps(DEFAULT_STATE))
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"state.json unreadable ({exc}); starting from defaults")
        return json.loads(json.dumps(DEFAULT_STATE))
    merged = json.loads(json.dumps(DEFAULT_STATE))
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _curl_fetch(url: str, headers: dict[str, str], timeout: int) -> tuple[bytes, str] | None:
    cmd = [
        "curl",
        "-sL",
        "--max-time",
        str(timeout),
        "-w",
        "\n%{http_code} %{url_effective}",
        "-A",
        headers.get("User-Agent", BROWSER_UA),
    ]
    for key, value in headers.items():
        if key.lower() == "user-agent":
            continue
        cmd.extend(["-H", f"{key}: {value}"])
    cmd.append(url)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 5, check=False)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        log(f"curl fallback failed for {url}: {exc}")
        return None
    if proc.returncode != 0:
        log(f"curl fallback exit {proc.returncode} for {url}")
        return None
    raw = proc.stdout
    if b"\n" not in raw:
        return None
    body, _, trailer = raw.rpartition(b"\n")
    parts = trailer.decode("utf-8", "replace").split(" ", 1)
    try:
        status = int(parts[0])
    except ValueError:
        return None
    final_url = parts[1] if len(parts) > 1 else url
    if status >= 400:
        log(f"curl HTTP {status} for {url}")
        return None
    return body, final_url


def fetch_bytes(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = HTTP_TIMEOUT,
) -> tuple[bytes, str] | None:
    """GET url. Tries urllib, then curl. Returns (body, final_url) or None."""
    hdrs = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), resp.geturl()
    except Exception as exc:
        log(f"urllib failed for {url}: {exc}; trying curl")
    return _curl_fetch(url, hdrs, timeout)


def fetch_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = HTTP_TIMEOUT,
) -> str | None:
    result = fetch_bytes(url, headers=headers, timeout=timeout)
    if result is None:
        return None
    body, _ = result
    return body.decode("utf-8", "replace")


def fetch_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = HTTP_TIMEOUT,
) -> Any | None:
    text = fetch_text(url, headers=headers, timeout=timeout)
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        log(f"JSON decode failed for {url}: {exc}")
        return None


def telegram_configured() -> bool:
    return bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))


def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        log("Telegram secrets missing; printing message instead")
        print(text)
        return False
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        if not body.get("ok"):
            log(f"Telegram API error: {body}")
            return False
        return True
    except Exception as exc:
        log(f"Telegram send failed: {exc}")
        return False


def fmt_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}%"


def fmt_delta(old: float | None, new: float | None) -> str:
    if old is None or new is None:
        return "n/a"
    delta = new - old
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.2f} pp"
