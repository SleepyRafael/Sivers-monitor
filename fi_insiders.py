"""Finansinspektionen PDMR insider monitor for Sivers Semiconductors."""

from __future__ import annotations

import argparse
import csv
import html
import io
import re
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

from common import BROWSER_UA, fetch_bytes, load_state, log, save_state, send_telegram

ISIN = "SE0003917798"
LEI = "254900UBKNY2EJ588J53"
ISSUER_NAME = "Sivers Semiconductors AB"
SEARCH_URL = (
    "https://marknadssok.fi.se/Publiceringsklient/en-GB/Search/Search"
    "?SearchFunctionType=Insyn&Utgivare=Sivers+Semiconductors+AB&button=search"
)
CSV_URLS = (
    "https://marknadssok.fi.se/Publiceringsklient/en-GB/Search/Search"
    "?SearchFunctionType=Insyn&Utgivare=Sivers+Semiconductors+AB&button=export",
    "https://marknadssok.fi.se/Publiceringsklient/sv-SE/Search/Search"
    "?SearchFunctionType=Insyn&Utgivare=Sivers+Semiconductors+AB&button=export",
)
HTML_URLS = (
    SEARCH_URL,
    "https://marknadssok.fi.se/Publiceringsklient/sv-SE/Search/Search"
    "?SearchFunctionType=Insyn&Utgivare=Sivers+Semiconductors+AB&button=search",
)
FI_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/csv,text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9,sv;q=0.8",
}
SEEN_CAP = 800
FETCH_RETRIES = 3
SPACE_CHARS = dict.fromkeys(map(ord, " \u00a0\u202f\u2009\u2007"), None)


def fetch_with_retry(url: str, timeout: int = 30) -> bytes | None:
    last_error = "no attempt"
    for attempt in range(1, FETCH_RETRIES + 1):
        result = fetch_bytes(url, headers=FI_HEADERS, timeout=timeout)
        if result is not None:
            body, final_url = result
            if body and b"PageNotFound" not in body[:400]:
                return body
            last_error = f"empty or not-found body from {final_url}"
        else:
            last_error = "fetch failed"
        log(f"FI insider fetch attempt {attempt}/{FETCH_RETRIES} failed for {url}: {last_error}")
        if attempt < FETCH_RETRIES:
            time.sleep(attempt * 1.5)
    return None


def decode_csv_bytes(blob: bytes) -> str | None:
    if not blob:
        return None
    if blob.startswith(b"\xff\xfe") or blob.startswith(b"\xfe\xff"):
        try:
            return blob.decode("utf-16")
        except UnicodeDecodeError:
            pass
    if b"\x00" in blob[:64]:
        try:
            return blob.decode("utf-16le")
        except UnicodeDecodeError:
            try:
                return blob.decode("utf-16")
            except UnicodeDecodeError:
                return None
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return blob.decode(encoding)
        except UnicodeDecodeError:
            continue
    return blob.decode("utf-8", "replace")


def normalize_fi_number(raw: str, *, decimal_comma: bool | None = None) -> float | None:
    text = html.unescape(raw or "").strip()
    if not text:
        return None
    text = text.translate(SPACE_CHARS)
    if not text:
        return None
    has_comma = "," in text
    has_dot = "." in text
    if decimal_comma is True:
        text = text.replace(".", "").replace(",", ".")
    elif decimal_comma is False:
        if has_comma and has_dot:
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif has_comma and not has_dot:
            parts = text.split(",")
            if len(parts) == 2 and len(parts[1]) == 3 and parts[0].isdigit() and parts[1].isdigit():
                # English HTML thousands: 463,930. Prices keep a decimal dot instead.
                text = "".join(parts)
            else:
                text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
    else:
        if has_comma and has_dot:
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif has_comma and not has_dot:
            parts = text.split(",")
            if len(parts) > 2:
                text = "".join(parts)
            elif len(parts) == 2 and len(parts[1]) == 3 and len(parts[0]) > 3:
                text = "".join(parts)
            else:
                text = text.replace(",", ".")
        else:
            text = text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _clean(value: str) -> str:
    text = html.unescape(value or "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _iso_date(raw: str) -> str:
    text = _clean(raw)
    if not text:
        return ""
    text = text.split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def transaction_key(item: dict[str, Any]) -> str:
    volume = item.get("volume")
    price = item.get("price")
    vol_txt = "" if volume is None else f"{float(volume):.4f}".rstrip("0").rstrip(".")
    px_txt = "" if price is None else f"{float(price):.6f}".rstrip("0").rstrip(".")
    return "|".join(
        [
            str(item.get("publication_date") or ""),
            str(item.get("person") or ""),
            str(item.get("nature") or ""),
            vol_txt,
            px_txt,
            str(item.get("status") or ""),
        ]
    )


def _row_matches_issuer(row: dict[str, str]) -> bool:
    blob = " ".join(row.values())
    return ISIN in blob.replace(" ", "") or LEI in blob or ISSUER_NAME.lower() in blob.lower()


def parse_csv_export(text: str) -> list[dict[str, Any]]:
    sample = text.lstrip("\ufeff")
    dialect_comma = ";" if sample.splitlines() and sample.splitlines()[0].count(";") >= 5 else ","
    reader = csv.DictReader(io.StringIO(sample), delimiter=dialect_comma)
    if not reader.fieldnames:
        return []
    headers = [_clean(name or "") for name in reader.fieldnames]
    swedish = any(h.lower().startswith("publiceringsdatum") for h in headers)
    field_map = {(_clean(name or "")): name for name in reader.fieldnames}

    def col(row: dict[str, str], *names: str) -> str:
        for name in names:
            raw_key = field_map.get(name)
            if raw_key is not None:
                return row.get(raw_key) or ""
        lower = {(_clean(k or "")).lower(): v for k, v in row.items()}
        for name in names:
            if name.lower() in lower:
                return lower[name.lower()] or ""
        return ""

    items: list[dict[str, Any]] = []
    for raw in reader:
        row = {(_clean(k or "")): (v or "") for k, v in raw.items()}
        if not _row_matches_issuer(row):
            continue
        volume = normalize_fi_number(
            col(row, "Volume", "Volym"),
            decimal_comma=swedish,
        )
        price = normalize_fi_number(
            col(row, "Price", "Pris"),
            decimal_comma=swedish,
        )
        item = {
            "publication_date": _iso_date(col(row, "Publication date", "Publiceringsdatum")),
            "person": _clean(
                col(
                    row,
                    "Person discharging managerial responsibilities",
                    "Person i ledande ställning",
                )
            ),
            "role": _clean(col(row, "Position", "Befattning")),
            "nature": _clean(col(row, "Nature of transaction", "Karaktär")),
            "volume": volume,
            "price": price,
            "currency": _clean(col(row, "Currency", "Valuta")),
            "transaction_date": _iso_date(col(row, "Transaction date", "Transaktionsdatum")),
            "status": _clean(col(row, "Status")) or "Current",
            "isin": _clean(col(row, "ISIN")),
            "lei": _clean(col(row, "LEI-code", "LEI-kod")),
        }
        if item["person"] and item["publication_date"]:
            items.append(item)
    return items


class InsiderTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_table = False
        self.in_tbody = False
        self.in_td = False
        self.in_th = False
        self.cell_text: list[str] = []
        self.row: list[str] = []
        self.rows: list[list[str]] = []
        self.headers: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.in_table = True
        if tag == "tbody" and self.in_table:
            self.in_tbody = True
        if tag == "tr" and self.in_table:
            self.row = []
        if tag == "td" and self.in_table:
            self.in_td = True
            self.cell_text = []
        if tag == "th" and self.in_table:
            self.in_th = True
            self.cell_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self.in_td:
            self.row.append(_clean("".join(self.cell_text)))
            self.in_td = False
        if tag == "th" and self.in_th:
            self.headers.append(_clean("".join(self.cell_text)))
            self.in_th = False
        if tag == "tr" and self.in_table and self.row:
            self.rows.append(self.row)
            self.row = []
        if tag == "tbody":
            self.in_tbody = False
        if tag == "table":
            self.in_table = False

    def handle_data(self, data: str) -> None:
        if self.in_td or self.in_th:
            self.cell_text.append(data)


def parse_html_table(page: str, *, swedish: bool) -> list[dict[str, Any]]:
    parser = InsiderTableParser()
    parser.feed(page)
    items: list[dict[str, Any]] = []
    for row in parser.rows:
        if len(row) < 14:
            continue
        blob = " ".join(row)
        if ISIN not in blob.replace(" ", "") and ISSUER_NAME.lower() not in blob.lower():
            continue
        # Publication, Issuer, Person, Position, Closely associated, Nature,
        # Instrument name, Instrument type, ISIN, Transaction date, Volume, Unit,
        # Price, Currency, Status, Details
        status = row[14] if len(row) > 14 else ""
        if status.lower() in {"notification", "anmälan", "details", "detaljer"}:
            status = "Current"
        item = {
            "publication_date": _iso_date(row[0]),
            "person": row[2],
            "role": row[3],
            "nature": row[5],
            "volume": normalize_fi_number(row[10], decimal_comma=swedish),
            "price": normalize_fi_number(row[12], decimal_comma=swedish),
            "currency": row[13],
            "transaction_date": _iso_date(row[9]),
            "status": status or "Current",
            "isin": row[8],
            "lei": LEI,
        }
        if item["person"] and item["publication_date"]:
            items.append(item)
    return items


def _next_html_page(page: str, current_url: str) -> str | None:
    match = re.search(
        r'href="([^"]*page=\d+[^"]*)"[^>]*>\s*(?:Next|Nästa)',
        page,
        flags=re.I,
    )
    if not match:
        return None
    return urljoin(current_url, html.unescape(match.group(1)))


def fetch_html_fallback() -> list[dict[str, Any]]:
    for url in HTML_URLS:
        swedish = "/sv-SE/" in url
        body = fetch_with_retry(url, timeout=30)
        if body is None:
            continue
        page = body.decode("utf-8", "replace")
        items = parse_html_table(page, swedish=swedish)
        seen_pages = {url}
        next_url = _next_html_page(page, url)
        pages = 1
        while next_url and next_url not in seen_pages and pages < 25:
            seen_pages.add(next_url)
            nxt = fetch_with_retry(next_url, timeout=30)
            if nxt is None:
                break
            next_page = nxt.decode("utf-8", "replace")
            more = parse_html_table(next_page, swedish=swedish)
            if not more:
                break
            items.extend(more)
            pages += 1
            next_url = _next_html_page(next_page, next_url)
        if items:
            log(f"FI insider HTML fallback parsed {len(items)} rows from {url}")
            return items
    return []


def fetch_transactions() -> tuple[list[dict[str, Any]], str] | None:
    for url in CSV_URLS:
        blob = fetch_with_retry(url, timeout=35)
        if blob is None:
            continue
        text = decode_csv_bytes(blob)
        if not text:
            log(f"FI insider CSV decode failed for {url}")
            continue
        items = parse_csv_export(text)
        if items:
            return items, "csv"
        log(f"FI insider CSV parsed 0 Sivers rows from {url}")
    html_items = fetch_html_fallback()
    if html_items:
        return html_items, "html"
    return None


def format_trade(item: dict[str, Any]) -> str:
    volume = item.get("volume")
    price = item.get("price")
    vol_txt = "n/a" if volume is None else f"{volume:,.0f}"
    px_txt = "n/a" if price is None else f"{price:g}"
    currency = item.get("currency") or ""
    return (
        f"Insider Name: {item.get('person') or 'n/a'}\n"
        f"Role: {item.get('role') or 'n/a'}\n"
        f"Transaction Type: {item.get('nature') or 'n/a'}\n"
        f"Shares: {vol_txt}\n"
        f"Price/Currency: {px_txt} {currency}\n"
        f"Transaction Date: {item.get('transaction_date') or 'n/a'}"
    )


def latest_item(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        return None
    return sorted(
        items,
        key=lambda row: (row.get("publication_date") or "", row.get("transaction_date") or ""),
        reverse=True,
    )[0]


def summary_text(items: list[dict[str, Any]], source: str) -> str:
    latest = latest_item(items)
    lines = [f"FI insiders: {len(items)} Sivers PDMR rows ({source})"]
    if latest:
        lines.append("Latest:")
        lines.append(format_trade(latest))
        lines.append(f"Publication date: {latest.get('publication_date')}")
    else:
        lines.append("No Sivers PDMR rows parsed")
    return "\n".join(lines)


def run(test: bool = False) -> str:
    fetched = fetch_transactions()
    if fetched is None:
        msg = "FI insiders: fetch failed"
        log(msg)
        return msg
    items, source = fetched
    summary = summary_text(items, source)
    if test:
        log(summary)
        return summary

    state = load_state()
    section = state.setdefault("fi_insiders", {})
    seen = list(section.get("seen") or [])
    seen_set = set(seen)
    keyed = [(transaction_key(item), item) for item in items]
    latest = latest_item(items)
    if latest:
        section["latest"] = {
            "publication_date": latest.get("publication_date"),
            "person": latest.get("person"),
            "role": latest.get("role"),
            "nature": latest.get("nature"),
            "volume": latest.get("volume"),
            "price": latest.get("price"),
            "currency": latest.get("currency"),
            "transaction_date": latest.get("transaction_date"),
            "status": latest.get("status"),
        }

    if not section.get("seeded"):
        section["seeded"] = True
        section["seen"] = [key for key, _ in keyed][-SEEN_CAP:]
        save_state(state)
        log("FI insiders seeded; no alert on first snapshot")
        return summary

    new_items = [item for key, item in keyed if key not in seen_set]
    for key, _item in keyed:
        if key not in seen_set:
            seen.append(key)
            seen_set.add(key)
    section["seen"] = seen[-SEEN_CAP:]
    save_state(state)
    if new_items:
        blocks = [
            "[FI_INSIDER — ROUTE: FUNDA BOT]\n" + format_trade(item) for item in new_items
        ]
        body = "\n\n".join(blocks)
        send_telegram(body)
        log(body)
    else:
        log("FI insiders: no new filings")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor FI PDMR insider filings")
    parser.add_argument("--test", action="store_true", help="Fetch and print; do not persist or alert")
    args = parser.parse_args()
    try:
        run(test=args.test)
    except Exception as exc:
        log(f"FI insiders error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
