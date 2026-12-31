"""Price gate, FX-implied Gettex 2DG, and SIVE/SOXX relative strength."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, time
from typing import Any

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

TICKERS = ("SIVE.ST", "SOXX", "EURSEK=X", "GBPEUR=X")
RS_FLOOR = 8.31
WATCH = 1.12
GATE = 1.02
FLUSH = 0.95
CEILING = 1.32
YAHOO_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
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


def quote_from_chart(result: dict[str, Any]) -> dict[str, Any]:
    meta = result.get("meta") or {}
    quote = ((result.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [_safe_float(x) for x in (quote.get("close") or [])]
    volumes = [_safe_float(x) for x in (quote.get("volume") or [])]
    closes = [x for x in closes if x is not None]
    volumes_clean = [x for x in volumes if x is not None]
    price = _safe_float(meta.get("regularMarketPrice"))
    if price is None and closes:
        price = closes[-1]
    volume = _safe_float(meta.get("regularMarketVolume"))
    if volume is None and volumes_clean:
        volume = volumes_clean[-1]
    avg_vol = None
    if len(volumes_clean) >= 2:
        window = volumes_clean[-21:-1] if len(volumes_clean) > 20 else volumes_clean[:-1]
        if window:
            avg_vol = sum(window) / len(window)
    return {"price": price, "volume": volume, "avg_volume_20d": avg_vol, "closes": closes}


def fetch_yfinance(ticker: str) -> dict[str, Any] | None:
    try:
        import yfinance as yf
    except ImportError:
        log("yfinance not installed")
        return None
    try:
        handle = yf.Ticker(ticker)
        hist = handle.history(period="1mo", auto_adjust=False)
        if hist is None or hist.empty:
            return None
        closes = [float(x) for x in hist["Close"].tolist() if x == x]
        volumes = [float(x) for x in hist["Volume"].tolist() if x == x]
        price = closes[-1] if closes else None
        volume = volumes[-1] if volumes else None
        avg_vol = None
        if len(volumes) >= 2:
            window = volumes[-21:-1] if len(volumes) > 20 else volumes[:-1]
            if window:
                avg_vol = sum(window) / len(window)
        return {"price": price, "volume": volume, "avg_volume_20d": avg_vol, "closes": closes}
    except Exception as exc:
        log(f"yfinance failed for {ticker}: {exc}")
        return None


def fetch_quote(ticker: str) -> dict[str, Any] | None:
    yf_quote = fetch_yfinance(ticker)
    chart = fetch_yahoo_chart(ticker)
    chart_quote = quote_from_chart(chart) if chart is not None else None
    if chart_quote and chart_quote.get("price") is not None:
        # Daily history can lag the live regularMarketPrice; prefer the chart meta price.
        merged = dict(yf_quote or {})
        merged.update({k: v for k, v in chart_quote.items() if v is not None})
        if yf_quote and yf_quote.get("avg_volume_20d") is not None:
            merged["avg_volume_20d"] = yf_quote["avg_volume_20d"]
        if yf_quote and yf_quote.get("volume") is not None:
            merged["volume"] = yf_quote["volume"]
        merged["source"] = "yahoo-chart+yfinance" if yf_quote else "yahoo-chart"
        return merged
    if yf_quote and yf_quote.get("price") is not None:
        yf_quote["source"] = "yfinance"
        return yf_quote
    return None


def load_tape() -> dict[str, Any] | None:
    quotes: dict[str, dict[str, Any]] = {}
    for ticker in TICKERS:
        quote = fetch_quote(ticker)
        if quote is None or quote.get("price") is None:
            log(f"quote missing for {ticker}")
            return None
        quotes[ticker] = quote
    sive = quotes["SIVE.ST"]["price"]
    soxx = quotes["SOXX"]["price"]
    eursek = quotes["EURSEK=X"]["price"]
    gbpeur = quotes["GBPEUR=X"]["price"]
    implied = sive / eursek if eursek else None
    rs = (sive / soxx) * 100 if soxx else None
    return {
        "sive": sive,
        "soxx": soxx,
        "eursek": eursek,
        "gbpeur": gbpeur,
        "implied": implied,
        "rs": rs,
        "volume": quotes["SIVE.ST"].get("volume"),
        "avg_volume_20d": quotes["SIVE.ST"].get("avg_volume_20d"),
        "sources": {k: v.get("source") for k, v in quotes.items()},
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


def gate_flags(implied: float) -> dict[str, bool]:
    return {
        "watch": implied <= WATCH,
        "gate": implied <= GATE,
        "flush": implied <= FLUSH,
        "ceiling": implied > CEILING,
    }


def tape_summary(tape: dict[str, Any]) -> str:
    vol = tape.get("volume")
    avg = tape.get("avg_volume_20d")
    vol_txt = "n/a"
    if vol is not None and avg:
        vol_txt = f"{vol:,.0f} vs 20d avg {avg:,.0f} ({vol / avg:.2f}x)"
    elif vol is not None:
        vol_txt = f"{vol:,.0f}"
    rs = tape.get("rs")
    rs_txt = "n/a" if rs is None else f"{rs:.2f} vs floor {RS_FLOOR:.2f}"
    return (
        "Tape\n"
        f"SIVE.ST: {tape['sive']:.4f} SEK\n"
        f"Implied 2DG: €{tape['implied']:.4f}\n"
        f"EURSEK: {tape['eursek']:.4f}  GBPEUR: {tape['gbpeur']:.4f}\n"
        f"SOXX: {tape['soxx']:.4f}\n"
        f"RS: {rs_txt}\n"
        f"Volume: {vol_txt}"
    )


def cross_alerts(prev: float | None, implied: float, armed: dict[str, bool]) -> tuple[list[str], dict[str, bool]]:
    flags = gate_flags(implied)
    alerts: list[str] = []
    new_armed = dict(armed)
    labels = {
        "watch": f"Technical Watch: implied 2DG €{implied:.4f} crossed <= €{WATCH:.2f}",
        "gate": f"Price Gate: implied 2DG €{implied:.4f} crossed <= €{GATE:.2f}",
        "flush": f"Quant Flush: implied 2DG €{implied:.4f} crossed <= €{FLUSH:.2f}",
        "ceiling": f"Tranche 1 Ceiling: implied 2DG €{implied:.4f} crossed > €{CEILING:.2f}",
    }
    for key, active in flags.items():
        if active and not armed.get(key):
            # First observation seeds last_implied without treating it as a cross
            # unless we already have a previous price.
            if prev is None:
                new_armed[key] = True
                continue
            crossed = False
            if key == "ceiling":
                crossed = prev <= CEILING and implied > CEILING
            elif key == "watch":
                crossed = prev > WATCH and implied <= WATCH
            elif key == "gate":
                crossed = prev > GATE and implied <= GATE
            elif key == "flush":
                crossed = prev > FLUSH and implied <= FLUSH
            if crossed:
                alerts.append(labels[key])
            new_armed[key] = True
        elif not active:
            new_armed[key] = False
    return alerts, new_armed


def append_history(tape: dict[str, Any], day: str) -> None:
    rows: list[dict[str, str]] = []
    if HISTORY_PATH.exists():
        with HISTORY_PATH.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    rows = [row for row in rows if row.get("date") != day]
    rows.append(
        {
            "date": day,
            "sive_close": f"{tape['sive']:.4f}",
            "implied_2dg_eur": f"{tape['implied']:.4f}",
            "volume": "" if tape.get("volume") is None else f"{tape['volume']:.0f}",
            "volume_20d_avg": ""
            if tape.get("avg_volume_20d") is None
            else f"{tape['avg_volume_20d']:.0f}",
            "rs": "" if tape.get("rs") is None else f"{tape['rs']:.4f}",
            "rs_floor": f"{RS_FLOOR:.2f}",
            "eursek": f"{tape['eursek']:.4f}",
            "gbpeur": f"{tape['gbpeur']:.4f}",
            "soxx": f"{tape['soxx']:.4f}",
        }
    )
    with HISTORY_PATH.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HISTORY_HEADER)
        writer.writeheader()
        writer.writerows(rows)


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
    if tape is None or tape.get("implied") is None:
        msg = "Tape: quote fetch failed"
        log(msg)
        return msg
    summary = tape_summary(tape)
    if test:
        log(summary)
        return summary

    state = load_state()
    section = state.setdefault("tape_gate", {})
    armed = section.get("armed") or {
        "watch": False,
        "gate": False,
        "flush": False,
        "ceiling": False,
    }

    if eod:
        day = now.strftime("%Y-%m-%d")
        if section.get("last_eod") == day and not force:
            log("EOD already recorded today")
            return summary
        append_history(tape, day)
        section["last_eod"] = day
        save_state(state)
        send_telegram("SIVE EOD\n" + summary)
        log("EOD summary sent")
        return summary

    prev = section.get("last_implied")
    alerts, new_armed = cross_alerts(prev, tape["implied"], armed)
    section["last_implied"] = tape["implied"]
    section["armed"] = new_armed
    save_state(state)
    if alerts:
        send_telegram("\n".join(alerts) + "\n\n" + summary)
        log("Tape gate alert: " + " | ".join(alerts))
    else:
        log(f"Tape implied €{tape['implied']:.4f}; no gate cross")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Track SIVE price gates and EOD tape")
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
