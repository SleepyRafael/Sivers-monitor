"""Finansinspektionen short-register monitor for Sivers Semiconductors."""

from __future__ import annotations

import argparse
import html
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

from common import (
    BROWSER_UA,
    fetch_bytes,
    fetch_text,
    fmt_delta,
    fmt_pct,
    load_state,
    log,
    london_now,
    save_state,
    send_telegram,
)
from tape_gate import patch_history_short_pct

ISSUER_URL = (
    "https://www.fi.se/en/our-registers/net-short-positions/emittent"
    "?id=254900UBKNY2EJ588J53"
)
AKTUELL_URL = "https://www.fi.se/BlankningsRegister/GetAktuellFile"
AGGREGAT_URL = "https://www.fi.se/BlankningsRegister/GetBlankningsregisterAggregat"
ISIN = "SE0003917798"
ISSUER_NAME = "Sivers Semiconductors"
HOLDER_MIN = 0.5
FI_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

ODS_NS = {
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
}


def parse_pct(raw: str) -> float | None:
    text = html.unescape(raw or "").strip().replace("%", "").replace(" ", "")
    if not text:
        return None
    if text.startswith("<"):
        return 0.0
    text = text.replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


class CurrentPositionsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_aktuella = False
        self.in_tbody = False
        self.in_td = False
        self.in_sum_table = False
        self.capture_sum = False
        self.cell_text: list[str] = []
        self.row: list[str] = []
        self.rows: list[list[str]] = []
        self.sum_percent: float | None = None
        self._table_id = ""
        self._last_label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "table":
            self._table_id = attr.get("id", "")
            if self._table_id == "aktuella":
                self.in_aktuella = True
        if tag == "tbody" and self.in_aktuella:
            self.in_tbody = True
        if tag == "tr" and self.in_tbody:
            self.row = []
        if tag == "td":
            self.in_td = True
            self.cell_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self.in_td:
            value = re.sub(r"\s+", " ", "".join(self.cell_text)).strip()
            if self.in_tbody:
                self.row.append(value)
            else:
                if value.lower() == "sum percent":
                    self.capture_sum = True
                elif self.capture_sum and self.sum_percent is None:
                    self.sum_percent = parse_pct(value)
                    self.capture_sum = False
            self.in_td = False
        if tag == "tr" and self.in_tbody and self.row:
            self.rows.append(self.row)
            self.row = []
        if tag == "tbody":
            self.in_tbody = False
        if tag == "table" and self.in_aktuella:
            self.in_aktuella = False

    def handle_data(self, data: str) -> None:
        if self.in_td:
            self.cell_text.append(data)


def parse_issuer_html(page: str) -> dict[str, Any] | None:
    parser = CurrentPositionsParser()
    parser.feed(page)
    holders: dict[str, dict[str, Any]] = {}
    for row in parser.rows:
        if len(row) < 4:
            continue
        holder, isin, pct_raw, date = row[0], row[1], row[2], row[3]
        if ISIN not in isin.replace(" ", ""):
            continue
        pct = parse_pct(pct_raw)
        if pct is None or pct <= HOLDER_MIN:
            continue
        holders[holder] = {"percent": pct, "date": date}
    if parser.sum_percent is None and not holders:
        return None
    return {
        "sum_percent": parser.sum_percent,
        "holders": holders,
        "source": "html",
    }


def _ods_rows(blob: bytes) -> list[list[str]]:
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        root = ET.fromstring(zf.read("content.xml"))
    rows: list[list[str]] = []
    for tr in root.findall(".//table:table-row", ODS_NS):
        cells: list[str] = []
        for tc in tr.findall("table:table-cell", ODS_NS):
            texts = [t.text or "" for t in tc.findall(".//text:p", ODS_NS)]
            cells.append(" ".join(texts).strip())
            repeated = tc.attrib.get(
                "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}number-columns-repeated"
            )
            if repeated:
                count = int(repeated)
                if 1 < count < 20:
                    cells.extend([""] * (count - 1))
        if any(cells):
            rows.append(cells)
    return rows


def parse_ods_fallback() -> dict[str, Any] | None:
    aktuell = fetch_bytes(AKTUELL_URL, headers=FI_HEADERS, timeout=30)
    aggregat = fetch_bytes(AGGREGAT_URL, headers=FI_HEADERS, timeout=30)
    if aktuell is None:
        log("FI ODS current file unavailable")
        return None
    holders: dict[str, dict[str, Any]] = {}
    for row in _ods_rows(aktuell[0]):
        joined = " ".join(row)
        if ISIN not in joined and ISSUER_NAME not in joined:
            continue
        if len(row) < 5:
            continue
        holder, _issuer, isin, pct_raw, date = row[0], row[1], row[2], row[3], row[4]
        if ISIN not in isin:
            continue
        pct = parse_pct(pct_raw)
        if pct is None or pct <= HOLDER_MIN:
            continue
        holders[holder] = {"percent": pct, "date": date}
    sum_percent = None
    if aggregat is not None:
        for row in _ods_rows(aggregat[0]):
            joined = " ".join(row)
            if "254900UBKNY2EJ588J53" in joined or ISSUER_NAME in joined:
                for cell in row:
                    pct = parse_pct(cell)
                    if pct is not None and pct >= 0.5:
                        sum_percent = pct
                        break
    if sum_percent is None and not holders:
        return None
    return {"sum_percent": sum_percent, "holders": holders, "source": "ods"}


def fetch_snapshot() -> dict[str, Any] | None:
    page = fetch_text(ISSUER_URL, headers=FI_HEADERS, timeout=25)
    if page and "Sum percent" in page:
        parsed = parse_issuer_html(page)
        if parsed and parsed.get("sum_percent") is not None:
            return parsed
        log("FI HTML parsed incompletely; trying ODS fallback")
    else:
        log("FI HTML unavailable; trying ODS fallback")
    return parse_ods_fallback()


def snapshot_lines(snapshot: dict[str, Any]) -> list[str]:
    lines = [f"Sum percent: {fmt_pct(snapshot.get('sum_percent'))} ({snapshot.get('source')})"]
    holders = snapshot.get("holders") or {}
    if not holders:
        lines.append("No named holders > 0.5%")
        return lines
    for name, info in sorted(holders.items(), key=lambda kv: kv[1]["percent"], reverse=True):
        lines.append(f"- {name}: {fmt_pct(info['percent'])} ({info.get('date', '')})")
    return lines


def diff_alert(old: dict[str, Any], new: dict[str, Any]) -> str | None:
    changes: list[str] = []
    old_sum = old.get("sum_percent")
    new_sum = new.get("sum_percent")
    if old_sum != new_sum:
        changes.append(
            f"Total short: {fmt_pct(old_sum)} -> {fmt_pct(new_sum)} ({fmt_delta(old_sum, new_sum)})"
        )
    old_holders = old.get("holders") or {}
    new_holders = new.get("holders") or {}
    names = sorted(set(old_holders) | set(new_holders))
    for name in names:
        prev = (old_holders.get(name) or {}).get("percent")
        curr = (new_holders.get(name) or {}).get("percent")
        if prev == curr:
            continue
        if prev is None:
            changes.append(f"{name}: new {fmt_pct(curr)}")
        elif curr is None:
            changes.append(f"{name}: {fmt_pct(prev)} -> exited >0.5%")
        else:
            changes.append(
                f"{name}: {fmt_pct(prev)} -> {fmt_pct(curr)} ({fmt_delta(prev, curr)})"
            )
    if not changes:
        return None
    return "FI shorts changed\n" + "\n".join(changes)


def run(test: bool = False) -> str:
    snapshot = fetch_snapshot()
    if snapshot is None:
        msg = "FI shorts: fetch failed"
        log(msg)
        return msg
    summary = "FI shorts\n" + "\n".join(snapshot_lines(snapshot))
    if test:
        log(summary)
        return summary

    state = load_state()
    section = state.setdefault("fi_shorts", {})
    if not section.get("seeded"):
        section["seeded"] = True
        section["sum_percent"] = snapshot.get("sum_percent")
        section["holders"] = snapshot.get("holders") or {}
        save_state(state)
        patch_history_short_pct(london_now().strftime("%Y-%m-%d"), snapshot.get("sum_percent"))
        log("FI shorts seeded; no alert on first snapshot")
        return summary

    alert = diff_alert(section, snapshot)
    section["sum_percent"] = snapshot.get("sum_percent")
    section["holders"] = snapshot.get("holders") or {}
    save_state(state)
    patch_history_short_pct(london_now().strftime("%Y-%m-%d"), snapshot.get("sum_percent"))
    if alert:
        send_telegram(alert)
        log(alert)
    else:
        log("FI shorts unchanged")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor FI net short positions")
    parser.add_argument("--test", action="store_true", help="Fetch and print; do not persist or alert")
    args = parser.parse_args()
    try:
        run(test=args.test)
    except Exception as exc:
        log(f"FI shorts error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
