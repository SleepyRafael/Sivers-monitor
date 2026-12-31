"""SIVE.ST tape gate: Stockholm OHLCV rules, RS, and EOD history."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from common import (
    BROWSER_UA,
    HISTORY_PATH,
    fetch_json,
    load_state,
    log,
    london_now,
    save_state,
    send_telegram,
)

STOCKHOLM = ZoneInfo("Europe/Stockholm")
SIVE = "SIVE.ST"
CONTEXT_TICKERS = ("SOXX", "EURSEK=X", "GBPEUR=X")
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
SIVE_RANGE = "6mo"

SPRING_LOW = 10.84
SPRING_CLOSE_MIN = 10.85
SPRING_CLOSE_MAX = 11.50
SPRING_RVOL = 1.5
SPRING_SESSIONS = 3
WATERFALL_CLOSE = 10.50
DEEP_BASE_LOW = 8.40
DEEP_BASE_HIGH = 10.15
BREAKOUT = 15.10
BREAKOUT_DAY2 = 14.90
BREAKOUT_RVOL_DAY1 = 1.8
BREAKOUT_RVOL_TWO_DAY = 1.2
FUNDA_CAP_EUR = 1.32
RS_FLOOR = 8.31
INFO_DAY1 = "INFO ONLY — above €1.32 Funda Cap (confirm with Funda Bot before bidding)"
INFO_DAY2 = "INFO ONLY — confirm with Funda Bot before bidding"

HISTORY_HEADER = [
    "date",
    "sive_close",
    "implied_2dg_eur",
    "volume",
    "volume_20d_avg",
    "rs",
    "rs_floor",
    "eursek",
    "gbpeur",
    "soxx",
    "sive_open",
    "sive_high",
    "sive_low",
    "rvol",
    "sma_20",
    "sma_50",
    "funda_cap_sek",
    "fi_short_pct",
]


def _safe_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        number = float(value)
        if number != number:  # NaN
            return None
        return number
    except (TypeError, ValueError):
        return None


def _fmt(value: float | None, digits: int = 4) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _csv_num(value: float | None, digits: int = 4) -> str:
    if value is None:
        return ""
    return f"{value:.{digits}f}"


def _sma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    chunk = values[-window:]
    return sum(chunk) / window


def fetch_yahoo_chart(ticker: str, range_: str = "1mo") -> dict[str, Any] | None:
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    for host in YAHOO_HOSTS:
        url = (
            f"https://{host}/v8/finance/chart/{ticker}"
            f"?interval=1d&range={range_}&events=div%2Csplit"
        )
        data = fetch_json(url, headers=headers)
        try:
            result = data["chart"]["result"][0]
            return result
        except (TypeError, KeyError, IndexError):
            log(f"Yahoo chart miss for {ticker} on {host}")
    return None


def _bar_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, STOCKHOLM).strftime("%Y-%m-%d")


def bars_from_chart(result: dict[str, Any]) -> list[dict[str, Any]]:
    stamps = result.get("timestamp") or []
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []
    bars: list[dict[str, Any]] = []
    for i, ts in enumerate(stamps):
        close = _safe_float(closes[i] if i < len(closes) else None)
        open_ = _safe_float(opens[i] if i < len(opens) else None)
        high = _safe_float(highs[i] if i < len(highs) else None)
        low = _safe_float(lows[i] if i < len(lows) else None)
        volume = _safe_float(volumes[i] if i < len(volumes) else None)
        if close is None and open_ is None and high is None and low is None:
            continue
        bars.append(
            {
                "date": _bar_date(int(ts)),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
    return bars


def bars_from_yfinance(ticker: str, period: str = "6mo") -> list[dict[str, Any]]:
    try:
        import yfinance as yf
    except ImportError:
        log("yfinance not installed")
        return []
    try:
        hist = yf.Ticker(ticker).history(period=period, auto_adjust=False)
    except Exception as exc:
        log(f"yfinance failed for {ticker}: {exc}")
        return []
    if hist is None or hist.empty:
        return []
    bars: list[dict[str, Any]] = []
    for idx, row in hist.iterrows():
        stamp = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
        if getattr(stamp, "tzinfo", None) is None:
            stamp = stamp.replace(tzinfo=STOCKHOLM)
        else:
            stamp = stamp.astimezone(STOCKHOLM)
        close = _safe_float(row.get("Close"))
        open_ = _safe_float(row.get("Open"))
        high = _safe_float(row.get("High"))
        low = _safe_float(row.get("Low"))
        volume = _safe_float(row.get("Volume"))
        if close is None and open_ is None:
            continue
        bars.append(
            {
                "date": stamp.strftime("%Y-%m-%d"),
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
    return bars


def fetch_sive_bars() -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    chart = fetch_yahoo_chart(SIVE, SIVE_RANGE)
    meta = (chart or {}).get("meta") or {}
    chart_bars = bars_from_chart(chart) if chart is not None else []
    yf_bars = bars_from_yfinance(SIVE, SIVE_RANGE)
    if chart_bars:
        bars = chart_bars
        source = "yahoo-chart+yfinance" if yf_bars else "yahoo-chart"
        if yf_bars:
            by_date = {bar["date"]: bar for bar in yf_bars}
            merged: list[dict[str, Any]] = []
            for bar in chart_bars:
                extra = by_date.get(bar["date"]) or {}
                filled = dict(bar)
                for key in ("open", "high", "low", "close", "volume"):
                    if filled.get(key) is None and extra.get(key) is not None:
                        filled[key] = extra[key]
                merged.append(filled)
            bars = merged
    elif yf_bars:
        bars = yf_bars
        source = "yfinance"
    else:
        return [], meta, "none"
    return bars, meta, source


def apply_live_meta(bars: list[dict[str, Any]], meta: dict[str, Any]) -> list[dict[str, Any]]:
    if not bars:
        return bars
    live = [dict(bar) for bar in bars]
    last = live[-1]
    price = _safe_float(meta.get("regularMarketPrice"))
    day_high = _safe_float(meta.get("regularMarketDayHigh"))
    day_low = _safe_float(meta.get("regularMarketDayLow"))
    day_vol = _safe_float(meta.get("regularMarketVolume"))
    today = datetime.now(STOCKHOLM).strftime("%Y-%m-%d")
    if last.get("date") == today or last.get("close") is None:
        if price is not None:
            last["close"] = price
        if day_high is not None:
            last["high"] = day_high if last.get("high") is None else max(last["high"], day_high)
        if day_low is not None:
            last["low"] = day_low if last.get("low") is None else min(last["low"], day_low)
        if day_vol is not None:
            last["volume"] = day_vol
    elif price is not None:
        last["close"] = price
    return live


def quote_from_chart(result: dict[str, Any]) -> dict[str, Any]:
    meta = result.get("meta") or {}
    bars = bars_from_chart(result)
    closes = [bar["close"] for bar in bars if bar.get("close") is not None]
    price = _safe_float(meta.get("regularMarketPrice"))
    if price is None and closes:
        price = closes[-1]
    return {"price": price, "closes": closes, "bars": bars}


def fetch_context_quote(ticker: str) -> dict[str, Any] | None:
    chart = fetch_yahoo_chart(ticker, SIVE_RANGE)
    chart_quote = quote_from_chart(chart) if chart is not None else None
    yf_bars = bars_from_yfinance(ticker, SIVE_RANGE)
    yf_price = yf_bars[-1]["close"] if yf_bars and yf_bars[-1].get("close") is not None else None
    if chart_quote and chart_quote.get("price") is not None:
        chart_quote["source"] = "yahoo-chart+yfinance" if yf_price is not None else "yahoo-chart"
        if not chart_quote.get("bars") and yf_bars:
            chart_quote["bars"] = yf_bars
        return chart_quote
    if yf_price is not None:
        return {
            "price": yf_price,
            "closes": [bar["close"] for bar in yf_bars if bar.get("close") is not None],
            "bars": yf_bars,
            "source": "yfinance",
        }
    return None


def completed_volumes(bars: list[dict[str, Any]]) -> list[float]:
    if not bars:
        return []
    today = datetime.now(STOCKHOLM).strftime("%Y-%m-%d")
    usable = bars[:-1] if bars[-1].get("date") == today else bars
    return [bar["volume"] for bar in usable if bar.get("volume") is not None]


def volume_sma_20(bars: list[dict[str, Any]]) -> float | None:
    volumes = completed_volumes(bars)
    if len(volumes) >= 20:
        window = volumes[-20:]
    elif len(volumes) >= 2:
        window = volumes
    else:
        return None
    return sum(window) / len(window)


def close_series(bars: list[dict[str, Any]]) -> list[float]:
    return [bar["close"] for bar in bars if bar.get("close") is not None]


def box_status(close: float | None, funda_cap_sek: float | None) -> str:
    if close is None:
        return "n/a"
    cap_txt = "n/a" if funda_cap_sek is None else f"{funda_cap_sek:.2f} SEK"
    if close < WATERFALL_CLOSE:
        zone = "WATERFALL"
    elif DEEP_BASE_LOW <= close <= DEEP_BASE_HIGH:
        zone = "DEEP BASE"
    elif close < SPRING_LOW:
        zone = "BELOW SPRING"
    elif close <= BREAKOUT:
        zone = "IN BOX 10.84-15.10"
    else:
        zone = "ABOVE 15.10"
    vs_cap = ""
    if funda_cap_sek is not None:
        vs_cap = " | above €1.32 cap" if close > funda_cap_sek else " | at/below €1.32 cap"
    return f"{zone} | €1.32 cap {cap_txt}{vs_cap}"


def load_tape() -> dict[str, Any] | None:
    bars, meta, sive_source = fetch_sive_bars()
    bars = apply_live_meta(bars, meta)
    if not bars or bars[-1].get("close") is None:
        log("SIVE.ST OHLCV missing")
        return None
    context: dict[str, dict[str, Any]] = {}
    for ticker in CONTEXT_TICKERS:
        quote = fetch_context_quote(ticker)
        if quote is None or quote.get("price") is None:
            log(f"quote missing for {ticker}")
            return None
        context[ticker] = quote

    last = bars[-1]
    prev = bars[-2] if len(bars) >= 2 else None
    sive = last["close"]
    soxx = context["SOXX"]["price"]
    eursek = context["EURSEK=X"]["price"]
    gbpeur = context["GBPEUR=X"]["price"]
    implied = sive / eursek if eursek else None
    rs = (sive / soxx) * 100 if soxx else None
    funda_cap_sek = FUNDA_CAP_EUR * eursek if eursek else None
    closes = close_series(bars)
    vol_avg = volume_sma_20(bars)
    volume = last.get("volume")
    rvol = (volume / vol_avg) if volume is not None and vol_avg else None
    return {
        "session_date": last.get("date"),
        "sive": sive,
        "open": last.get("open"),
        "high": last.get("high"),
        "low": last.get("low"),
        "prior_close": None if prev is None else prev.get("close"),
        "prior_bar": prev,
        "soxx": soxx,
        "eursek": eursek,
        "gbpeur": gbpeur,
        "implied": implied,
        "rs": rs,
        "funda_cap_sek": funda_cap_sek,
        "volume": volume,
        "avg_volume_20d": vol_avg,
        "rvol": rvol,
        "sma_20": _sma(closes, 20),
        "sma_50": _sma(closes, 50),
        "bars": bars,
        "soxx_bars": context["SOXX"].get("bars") or [],
        "eursek_bars": context["EURSEK=X"].get("bars") or [],
        "sources": {
            SIVE: sive_source,
            **{k: v.get("source") for k, v in context.items()},
        },
        "box_status": box_status(sive, funda_cap_sek),
    }


def in_session(now: datetime | None = None) -> bool:
    now = now or london_now()
    if now.weekday() >= 5:
        return False
    current = now.time()
    return time(7, 30) <= current <= time(16, 45)


def in_eod_window(now: datetime | None = None) -> bool:
    now = now or london_now()
    if now.weekday() >= 5:
        return False
    current = now.time()
    return time(16, 35) <= current <= time(17, 15)


def tape_summary(tape: dict[str, Any]) -> str:
    vol = tape.get("volume")
    avg = tape.get("avg_volume_20d")
    rvol = tape.get("rvol")
    vol_txt = "n/a"
    if vol is not None and avg and rvol is not None:
        vol_txt = f"{vol:,.0f} vs 20d avg {avg:,.0f} (RVOL {rvol:.2f}x)"
    elif vol is not None:
        vol_txt = f"{vol:,.0f}"
    dist_spring = None if tape.get("sive") is None else tape["sive"] - SPRING_LOW
    dist_break = None if tape.get("sive") is None else BREAKOUT - tape["sive"]
    implied = tape.get("implied")
    implied_txt = "n/a" if implied is None else f"€{implied:.4f}"
    return (
        "Tape\n"
        f"SIVE.ST: {_fmt(tape.get('sive'))} SEK  "
        f"O {_fmt(tape.get('open'))} H {_fmt(tape.get('high'))} L {_fmt(tape.get('low'))}\n"
        f"RVOL: {vol_txt}\n"
        f"SMA20: {_fmt(tape.get('sma_20'))}  SMA50: {_fmt(tape.get('sma_50'))}\n"
        f"RS SIVE/SOXX: {_fmt(tape.get('rs'), 2)}\n"
        f"€1.32 Funda Cap: {_fmt(tape.get('funda_cap_sek'), 2)} SEK\n"
        f"Implied 2DG (T212 ref): {implied_txt}\n"
        f"Distance to 10.84: {_fmt(dist_spring, 2)} SEK  "
        f"Distance to 15.10: {_fmt(dist_break, 2)} SEK\n"
        f"Box: {tape.get('box_status')}\n"
        f"EURSEK: {_fmt(tape.get('eursek'))}  GBPEUR: {_fmt(tape.get('gbpeur'))}  "
        f"SOXX: {_fmt(tape.get('soxx'))}"
    )


def snapshot_from_tape(tape: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_date": tape.get("session_date"),
        "sive_close": tape.get("sive"),
        "sive_open": tape.get("open"),
        "sive_high": tape.get("high"),
        "sive_low": tape.get("low"),
        "volume": tape.get("volume"),
        "volume_20d_avg": tape.get("avg_volume_20d"),
        "rvol": tape.get("rvol"),
        "sma_20": tape.get("sma_20"),
        "sma_50": tape.get("sma_50"),
        "rs": tape.get("rs"),
        "funda_cap_sek": tape.get("funda_cap_sek"),
        "implied_2dg_eur": tape.get("implied"),
        "eursek": tape.get("eursek"),
        "soxx": tape.get("soxx"),
        "box_status": tape.get("box_status"),
        "dist_1084": None if tape.get("sive") is None else tape["sive"] - SPRING_LOW,
        "dist_1510": None if tape.get("sive") is None else BREAKOUT - tape["sive"],
    }


def default_rules() -> dict[str, Any]:
    return {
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
        "last_spring_watch": None,
    }


def sessions_since(bars: list[dict[str, Any]], start_date: str | None) -> int | None:
    if not start_date:
        return None
    dates = [bar["date"] for bar in bars if bar.get("date")]
    if start_date not in dates:
        later = [d for d in dates if d >= start_date]
        if not later:
            return None
        start_date = later[0]
    return dates.index(dates[-1]) - dates.index(start_date)


def evaluate_intraday(tape: dict[str, Any], rules: dict[str, Any]) -> list[str]:
    alerts: list[str] = []
    spring = rules.setdefault("spring", default_rules()["spring"])
    low = tape.get("low")
    rvol = tape.get("rvol")
    session = tape.get("session_date")
    if (
        low is not None
        and rvol is not None
        and low < SPRING_LOW
        and rvol >= SPRING_RVOL
        and spring.get("watch_alerted") != session
    ):
        spring["armed"] = True
        spring["sweep_date"] = session
        spring["watch_alerted"] = session
        spring["confirmed_alerted"] = None
        alerts.append(
            "[SPRING_WATCH] SIVE.ST intraday low "
            f"{low:.2f} SEK < {SPRING_LOW:.2f} with RVOL {rvol:.2f}x. "
            "3-trading-day spring window armed."
        )
    elapsed = sessions_since(tape.get("bars") or [], spring.get("sweep_date"))
    if spring.get("armed") and elapsed is not None and elapsed > SPRING_SESSIONS:
        spring["armed"] = False
    return alerts


def _weekly_close(bars: list[dict[str, Any]]) -> tuple[str | None, float | None]:
    weeks: dict[tuple[int, int], float] = {}
    last_key: tuple[int, int] | None = None
    for bar in bars:
        close = bar.get("close")
        day = bar.get("date")
        if close is None or not day:
            continue
        iso = datetime.strptime(day, "%Y-%m-%d").isocalendar()
        key = (iso.year, iso.week)
        weeks[key] = close
        last_key = key
    if last_key is None:
        return None, None
    year, week = last_key
    return f"{year}-W{week:02d}", weeks[last_key]


def evaluate_eod(tape: dict[str, Any], rules: dict[str, Any]) -> list[str]:
    alerts = evaluate_intraday(tape, rules)
    close = tape.get("sive")
    open_ = tape.get("open")
    low = tape.get("low")
    prior_close = tape.get("prior_close")
    rvol = tape.get("rvol")
    session = tape.get("session_date")
    bars = tape.get("bars") or []
    spring = rules.setdefault("spring", default_rules()["spring"])
    deep = rules.setdefault("deep_base", default_rules()["deep_base"])
    breakout = rules.setdefault("breakout", default_rules()["breakout"])

    elapsed = sessions_since(bars, spring.get("sweep_date"))
    if (
        spring.get("armed")
        and close is not None
        and elapsed is not None
        and 0 <= elapsed <= SPRING_SESSIONS
        and SPRING_CLOSE_MIN <= close <= SPRING_CLOSE_MAX
        and spring.get("confirmed_alerted") != session
    ):
        spring["confirmed_alerted"] = session
        spring["armed"] = False
        alerts.append(
            "[SPRING_CONFIRMED] v3.0 Rule 2 Wyckoff Spring Reclaim Confirmed. "
            f"SIVE.ST close {close:.2f} SEK."
        )
    elif spring.get("armed") and elapsed is not None and elapsed > SPRING_SESSIONS:
        spring["armed"] = False

    if close is not None and close < WATERFALL_CLOSE:
        if not rules.get("waterfall_alerted"):
            rules["waterfall_alerted"] = True
            alerts.append(
                "[WATERFALL_STAND_DOWN] v3.0 Hard Kill-Switch: Daily close < 10.50 SEK. "
                "Stand down / £0 until 2-day floor hold."
            )
    elif close is not None and close >= WATERFALL_CLOSE:
        rules["waterfall_alerted"] = False

    week_id, week_close = _weekly_close(bars)
    if (
        week_close is not None
        and week_close < DEEP_BASE_LOW
        and week_id
        and deep.get("weekly_warn_week") != week_id
    ):
        deep["weekly_warn_week"] = week_id
        alerts.append(
            "[DEEP_BASE_2D_HOLD] Weekly close "
            f"{week_close:.2f} SEK < {DEEP_BASE_LOW:.2f} SEK warning."
        )

    in_deep = close is not None and DEEP_BASE_LOW <= close <= DEEP_BASE_HIGH
    if in_deep and low is not None:
        if not deep.get("in_zone") or deep.get("reversal_low") is None:
            deep["in_zone"] = True
            deep["reversal_low"] = low
            deep["hold_streak"] = 0
        elif low < float(deep["reversal_low"]):
            deep["reversal_low"] = low
            deep["hold_streak"] = 0
        elif low > float(deep["reversal_low"]):
            deep["hold_streak"] = int(deep.get("hold_streak") or 0) + 1
        else:
            deep["hold_streak"] = 0
        green = (
            open_ is not None
            and close > open_
            and prior_close is not None
            and close > prior_close
        )
        if (
            int(deep.get("hold_streak") or 0) >= 2
            and green
            and deep.get("last_alert_date") != session
        ):
            deep["last_alert_date"] = session
            alerts.append(
                "[DEEP_BASE_2D_HOLD] Two consecutive daily lows held above reversal low "
                f"{float(deep['reversal_low']):.2f} SEK with a green close {close:.2f} SEK."
            )
    else:
        deep["in_zone"] = False
        deep["reversal_low"] = None
        deep["hold_streak"] = 0

    if breakout.get("day2_pending") and breakout.get("day1_date") and session != breakout.get("day1_date"):
        if close is not None and breakout.get("day2_done_date") != session:
            tag = "BREAKOUT_CONFIRMED" if close >= BREAKOUT_DAY2 else "BREAKOUT_ABORT"
            alerts.append(
                f"[{tag}] SIVE.ST close {close:.2f} SEK vs {BREAKOUT_DAY2:.2f}. {INFO_DAY2}"
            )
            breakout["day2_done_date"] = session
        breakout["day2_pending"] = False

    prior_bar = tape.get("prior_bar") or {}
    two_day = (
        close is not None
        and close > BREAKOUT
        and prior_bar.get("close") is not None
        and prior_bar["close"] > BREAKOUT
        and rvol is not None
        and rvol >= BREAKOUT_RVOL_TWO_DAY
    )
    day1 = (
        close is not None
        and close > BREAKOUT
        and rvol is not None
        and rvol >= BREAKOUT_RVOL_DAY1
    )
    if (day1 or two_day) and breakout.get("day1_date") != session:
        cap = tape.get("funda_cap_sek")
        cap_txt = "n/a" if cap is None else f"{cap:.2f} SEK"
        reason = (
            f"close {close:.2f} > {BREAKOUT:.2f} on RVOL {rvol:.2f}x"
            if day1
            else f"2 consecutive closes > {BREAKOUT:.2f} on RVOL {rvol:.2f}x"
        )
        alerts.append(
            f"[BREAKOUT_DAY1] {reason}. Trigger {BREAKOUT:.2f} SEK; "
            f"live €1.32 Funda Cap {cap_txt}. {INFO_DAY1}"
        )
        breakout["day1_date"] = session
        breakout["day2_pending"] = True
        breakout["day2_done_date"] = None

    return alerts


def eod_summary(tape: dict[str, Any]) -> str:
    return "[EOD_SUMMARY]\n" + tape_summary(tape)


def _history_row_from_tape(tape: dict[str, Any], day: str, fi_short: float | None) -> dict[str, str]:
    return {
        "date": day,
        "sive_close": _csv_num(tape.get("sive")),
        "implied_2dg_eur": _csv_num(tape.get("implied")),
        "volume": "" if tape.get("volume") is None else f"{tape['volume']:.0f}",
        "volume_20d_avg": ""
        if tape.get("avg_volume_20d") is None
        else f"{tape['avg_volume_20d']:.0f}",
        "rs": "" if tape.get("rs") is None else f"{tape['rs']:.4f}",
        "rs_floor": f"{RS_FLOOR:.2f}",
        "eursek": _csv_num(tape.get("eursek")),
        "gbpeur": _csv_num(tape.get("gbpeur")),
        "soxx": _csv_num(tape.get("soxx")),
        "sive_open": _csv_num(tape.get("open")),
        "sive_high": _csv_num(tape.get("high")),
        "sive_low": _csv_num(tape.get("low")),
        "rvol": "" if tape.get("rvol") is None else f"{tape['rvol']:.4f}",
        "sma_20": _csv_num(tape.get("sma_20")),
        "sma_50": _csv_num(tape.get("sma_50")),
        "funda_cap_sek": _csv_num(tape.get("funda_cap_sek")),
        "fi_short_pct": "" if fi_short is None else f"{fi_short:.4f}",
    }


def load_history_rows() -> list[dict[str, str]]:
    if not HISTORY_PATH.exists():
        return []
    with HISTORY_PATH.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_history_rows(rows: list[dict[str, str]]) -> None:
    cleaned = []
    for row in rows:
        cleaned.append({key: row.get(key, "") for key in HISTORY_HEADER})
    with HISTORY_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HISTORY_HEADER)
        writer.writeheader()
        writer.writerows(cleaned)


def _close_map(bars: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for bar in bars:
        if bar.get("date") and bar.get("close") is not None:
            out[bar["date"]] = bar["close"]
    return out


def backfill_history(tape: dict[str, Any], fi_short: float | None) -> list[dict[str, str]]:
    bars = tape.get("bars") or []
    soxx_map = _close_map(tape.get("soxx_bars") or [])
    eur_map = _close_map(tape.get("eursek_bars") or [])
    rows: list[dict[str, str]] = []
    closes: list[float] = []
    volumes: list[float] = []
    last_soxx = tape.get("soxx")
    last_eur = tape.get("eursek")
    for i, bar in enumerate(bars):
        close = bar.get("close")
        if close is None:
            continue
        closes.append(close)
        day = bar["date"]
        soxx = soxx_map.get(day, last_soxx)
        eursek = eur_map.get(day, last_eur)
        if soxx is not None:
            last_soxx = soxx
        if eursek is not None:
            last_eur = eursek
        prior_vols = volumes[-20:] if volumes else []
        avg = sum(prior_vols) / len(prior_vols) if prior_vols else None
        volume = bar.get("volume")
        if volume is not None:
            volumes.append(volume)
        rvol = (volume / avg) if volume is not None and avg else None
        implied = (close / eursek) if eursek else None
        rs = (close / soxx) * 100 if soxx else None
        cap = FUNDA_CAP_EUR * eursek if eursek else None
        is_last = i == len(bars) - 1
        rows.append(
            {
                "date": day,
                "sive_close": f"{close:.4f}",
                "implied_2dg_eur": "" if implied is None else f"{implied:.4f}",
                "volume": "" if volume is None else f"{volume:.0f}",
                "volume_20d_avg": "" if avg is None else f"{avg:.0f}",
                "rs": "" if rs is None else f"{rs:.4f}",
                "rs_floor": f"{RS_FLOOR:.2f}",
                "eursek": "" if eursek is None else f"{eursek:.4f}",
                "gbpeur": _csv_num(tape.get("gbpeur")) if is_last else "",
                "soxx": "" if soxx is None else f"{soxx:.4f}",
                "sive_open": _csv_num(bar.get("open")),
                "sive_high": _csv_num(bar.get("high")),
                "sive_low": _csv_num(bar.get("low")),
                "rvol": "" if rvol is None else f"{rvol:.4f}",
                "sma_20": _csv_num(_sma(closes, 20)),
                "sma_50": _csv_num(_sma(closes, 50)),
                "funda_cap_sek": "" if cap is None else f"{cap:.4f}",
                "fi_short_pct": "" if (not is_last or fi_short is None) else f"{fi_short:.4f}",
            }
        )
    return rows


def append_history(tape: dict[str, Any], day: str, fi_short: float | None) -> None:
    rows = load_history_rows()
    if len(rows) < 40:
        preserved = {row.get("date"): row.get("fi_short_pct", "") for row in rows}
        rows = backfill_history(tape, fi_short)
        for row in rows:
            if preserved.get(row["date"]):
                row["fi_short_pct"] = preserved[row["date"]]
    rows = [row for row in rows if row.get("date") != day]
    rows.append(_history_row_from_tape(tape, day, fi_short))
    write_history_rows(rows)


def patch_history_short_pct(day: str, fi_short: float | None) -> None:
    if fi_short is None or not HISTORY_PATH.exists():
        return
    rows = load_history_rows()
    changed = False
    for row in rows:
        if row.get("date") == day:
            row["fi_short_pct"] = f"{fi_short:.4f}"
            changed = True
    if changed:
        write_history_rows(rows)


def run(test: bool = False, eod: bool = False, force: bool = False) -> str:
    now = london_now()
    if not test and not force:
        if eod and not in_eod_window(now):
            log("tape_gate EOD outside 16:35-17:15 UK; skipping")
            return "Tape EOD skipped (outside window)"
        if not eod and not in_session(now):
            log("tape_gate outside Mon-Fri 07:30-16:45 UK; skipping")
            return "Tape skipped (outside session)"

    tape = load_tape()
    if tape is None or tape.get("sive") is None:
        msg = "Tape: quote fetch failed"
        log(msg)
        return msg
    summary = tape_summary(tape)
    if test:
        preview_rules = default_rules()
        preview = evaluate_eod(tape, preview_rules)
        extra = ("\nPreview alerts:\n" + "\n".join(preview)) if preview else "\nPreview alerts: none"
        text = summary + extra
        log(text)
        return text

    state = load_state()
    section = state.setdefault("tape_gate", {})
    rules = section.get("rules") or default_rules()
    section["snapshot"] = snapshot_from_tape(tape)
    fi_short = (state.get("fi_shorts") or {}).get("sum_percent")

    if eod:
        day = tape.get("session_date") or now.strftime("%Y-%m-%d")
        if section.get("last_eod") == day and not force:
            log("EOD already recorded today")
            save_state(state)
            return summary
        alerts = evaluate_eod(tape, rules)
        append_history(tape, day, fi_short if isinstance(fi_short, (int, float)) else None)
        section["rules"] = rules
        section["last_eod"] = day
        section["last_sive"] = tape["sive"]
        save_state(state)
        body = eod_summary(tape)
        if alerts:
            body = "\n".join(alerts) + "\n\n" + body
        send_telegram(body)
        log("EOD summary sent")
        return summary

    alerts = evaluate_intraday(tape, rules)
    section["rules"] = rules
    section["last_sive"] = tape["sive"]
    save_state(state)
    if alerts:
        send_telegram("\n".join(alerts) + "\n\n" + summary)
        log("Tape gate alert: " + " | ".join(alerts))
    else:
        log(f"Tape SIVE.ST {tape['sive']:.4f} SEK; no spring watch")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Track SIVE.ST tape gates and EOD tape")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--eod", action="store_true")
    parser.add_argument("--force", action="store_true", help="Ignore session window")
    args = parser.parse_args()
    try:
        run(test=args.test, eod=args.eod, force=args.force)
    except Exception as exc:
        log(f"tape_gate error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
