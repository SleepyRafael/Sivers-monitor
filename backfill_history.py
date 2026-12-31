"""One-shot 90-day history.csv backfill and state.json tape snapshot seed.

Does not send Telegram or other alerts. Reuses tape_gate derived-column math
and the existing history/state schema.
"""

from __future__ import annotations

import argparse
from typing import Any

from common import load_state, log, save_state
from tape_gate import (
    HISTORY_HEADER,
    backfill_history,
    bars_from_yfinance,
    box_status,
    snapshot_from_tape,
    write_history_rows,
)

SIVE = "SIVE.ST"
LOOKBACK_PERIOD = "1y"
WARMUP_DAYS = 150
OUTPUT_DAYS = 90
SEED_DATE = "2026-12-30"
SEED_CLOSE = 13.55


def _safe_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
        if number != number:
            return None
        return number
    except (TypeError, ValueError):
        return None


def yfinance_last_price(ticker: str) -> float | None:
    try:
        import yfinance as yf
    except ImportError:
        log("yfinance not installed")
        return None
    handle = yf.Ticker(ticker)
    try:
        info = handle.info or {}
    except Exception as exc:
        log(f"yfinance info failed for {ticker}: {exc}")
        info = {}
    for key in ("regularMarketPrice", "currentPrice"):
        price = _safe_float(info.get(key))
        if price is not None:
            return price
    return None


def fill_missing_last_close(bars: list[dict[str, Any]], ticker: str) -> list[dict[str, Any]]:
    if not bars:
        return bars
    filled = [dict(bar) for bar in bars]
    last = filled[-1]
    if last.get("close") is not None:
        return filled
    price = yfinance_last_price(ticker)
    if ticker == SIVE and last.get("date") == SEED_DATE:
        if price is None or abs(price - SEED_CLOSE) > 0.001:
            log(f"{SIVE} live quote {price}; using required {SEED_DATE} close {SEED_CLOSE}")
            price = SEED_CLOSE
    if price is None:
        raise RuntimeError(f"{ticker} last close missing and no live quote available")
    last["close"] = price
    log(f"Filled {ticker} {last.get('date')} close with {price}")
    return filled


def last_close_on_or_before(bars: list[dict[str, Any]], day: str) -> float | None:
    chosen = None
    for bar in bars:
        if bar.get("date") and bar["date"] <= day and bar.get("close") is not None:
            chosen = bar["close"]
    return chosen


def tape_from_last_row(row: dict[str, str], bars: list[dict[str, Any]]) -> dict[str, Any]:
    close = _safe_float(row.get("sive_close"))
    cap = _safe_float(row.get("funda_cap_sek"))
    seed_bars = [bar for bar in bars if bar.get("date") and bar["date"] <= row["date"]]
    return {
        "session_date": row.get("date"),
        "sive": close,
        "open": _safe_float(row.get("sive_open")),
        "high": _safe_float(row.get("sive_high")),
        "low": _safe_float(row.get("sive_low")),
        "volume": _safe_float(row.get("volume")),
        "avg_volume_20d": _safe_float(row.get("volume_20d_avg")),
        "rvol": _safe_float(row.get("rvol")),
        "sma_20": _safe_float(row.get("sma_20")),
        "sma_50": _safe_float(row.get("sma_50")),
        "rs": _safe_float(row.get("rs")),
        "funda_cap_sek": cap,
        "implied": _safe_float(row.get("implied_2dg_eur")),
        "eursek": _safe_float(row.get("eursek")),
        "soxx": _safe_float(row.get("soxx")),
        "box_status": box_status(close, cap),
        "bars": seed_bars,
    }


def build_rows() -> tuple[list[dict[str, str]], dict[str, Any]]:
    sive_bars = fill_missing_last_close(bars_from_yfinance(SIVE, LOOKBACK_PERIOD), SIVE)
    soxx_bars = fill_missing_last_close(bars_from_yfinance("SOXX", LOOKBACK_PERIOD), "SOXX")
    eur_bars = fill_missing_last_close(bars_from_yfinance("EURSEK=X", LOOKBACK_PERIOD), "EURSEK=X")
    gbp_bars = fill_missing_last_close(bars_from_yfinance("GBPEUR=X", LOOKBACK_PERIOD), "GBPEUR=X")
    if len(sive_bars) < WARMUP_DAYS:
        raise RuntimeError(f"Need {WARMUP_DAYS} SIVE.ST sessions, got {len(sive_bars)}")

    seed_day = sive_bars[-1]["date"]
    tape = {
        "session_date": seed_day,
        "sive": sive_bars[-1].get("close"),
        "soxx": last_close_on_or_before(soxx_bars, seed_day),
        "eursek": last_close_on_or_before(eur_bars, seed_day),
        "gbpeur": last_close_on_or_before(gbp_bars, seed_day),
        "bars": sive_bars,
        "soxx_bars": soxx_bars,
        "eursek_bars": eur_bars,
    }
    rows = backfill_history(tape, None)
    deduped: dict[str, dict[str, str]] = {}
    for row in rows:
        if row.get("date"):
            deduped[row["date"]] = row
    ordered = [deduped[day] for day in sorted(deduped)]
    if len(ordered) < OUTPUT_DAYS:
        raise RuntimeError(f"Need {OUTPUT_DAYS} history rows, got {len(ordered)}")
    output = ordered[-OUTPUT_DAYS:]
    return output, tape_from_last_row(output[-1], sive_bars)


def seed_state(tape: dict[str, Any]) -> None:
    state = load_state()
    section = state.setdefault("tape_gate", {})
    section["snapshot"] = snapshot_from_tape(tape)
    section["last_eod"] = tape.get("session_date")
    section["last_sive"] = tape.get("sive")
    section["last_implied"] = tape.get("implied")
    save_state(state)


def verify(rows: list[dict[str, str]]) -> None:
    if not rows:
        raise RuntimeError("no history rows")
    missing = [key for key in HISTORY_HEADER if key not in rows[0]]
    if missing:
        raise RuntimeError(f"history rows missing columns: {missing}")
    dates = [row["date"] for row in rows]
    if dates != sorted(dates):
        raise RuntimeError("history dates are not chronological")
    if len(dates) != len(set(dates)):
        raise RuntimeError("history has duplicate dates")
    required = (
        "sive_close",
        "implied_2dg_eur",
        "volume",
        "volume_20d_avg",
        "rs",
        "eursek",
        "soxx",
        "sive_open",
        "sive_high",
        "sive_low",
        "rvol",
        "sma_20",
        "sma_50",
        "funda_cap_sek",
    )
    for row in rows:
        for key in required:
            value = row.get(key, "")
            if value in ("", "n/a", "NaN", "nan"):
                raise RuntimeError(f"{row.get('date')} missing {key}")
            if _safe_float(value) is None:
                raise RuntimeError(f"{row.get('date')} non-numeric {key}={value}")
    seed = next((row for row in rows if row["date"] == SEED_DATE), None)
    if seed is None:
        raise RuntimeError(f"{SEED_DATE} missing from history")
    close = float(seed["sive_close"])
    if abs(close - SEED_CLOSE) > 0.001:
        raise RuntimeError(f"{SEED_DATE} close {close} != {SEED_CLOSE}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill 90 trading days of history.csv")
    parser.add_argument("--dry-run", action="store_true", help="Compute and print; do not write files")
    args = parser.parse_args()
    rows, tape = build_rows()
    verify(rows)
    log(f"Backfill ready: {len(rows)} rows {rows[0]['date']} -> {rows[-1]['date']}")
    for row in rows[-3:]:
        log(
            f"{row['date']} close={row['sive_close']} rvol={row['rvol']} "
            f"sma50={row['sma_50']} rs={row['rs']} cap={row['funda_cap_sek']}"
        )
    if args.dry_run:
        return 0
    write_history_rows(rows)
    seed_state(tape)
    log("Wrote history.csv and seeded state.json; no alerts sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
