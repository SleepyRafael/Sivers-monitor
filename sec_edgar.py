"""SEC EDGAR dual-listing and ADR monitor for Sivers Semiconductors."""

from __future__ import annotations

import argparse
import os
import time
from typing import Any
from urllib.parse import quote

from common import fetch_json, load_state, log, save_state, send_telegram

CIK = "0002157475"
SUBMISSIONS_URL = f"https://data.sec.gov/submissions/CIK{CIK}.json"
EFTS_BASE = (
    "https://efts.sec.gov/LATEST/search-index?q="
    + quote('"Sivers Semiconductors"')
)
# forms=F-6EF, ciks=, and from= pagination returned HTTP 500 in live checks.
# Single-form queries for 6-K / 20-F / F-1 work; F-6EF is covered by the CIK submissions feed.
EFTS_QUERIES = (
    EFTS_BASE + "&sort=desc",
    EFTS_BASE + "&forms=6-K&sort=desc",
    EFTS_BASE + "&forms=20-F&sort=desc",
    EFTS_BASE + "&forms=F-1&sort=desc",
)
WATCH_PREFIXES = ("F-1", "20-F", "6-K", "F-6")
ETF_FORMS = {
    "N-1A",
    "N-1A/A",
    "485APOS",
    "485BPOS",
    "485BXT",
    "497",
    "497K",
    "NPORT-P",
    "NPORT-P/A",
    "N-CSR",
    "N-CSR/A",
    "N-CSRS",
    "N-CSRS/A",
}


def sec_headers() -> dict[str, str] | None:
    ua = os.environ.get("SEC_USER_AGENT", "").strip()
    if not ua:
        log("SEC_USER_AGENT missing; skipping EDGAR requests")
        return None
    return {
        "User-Agent": ua,
        "Accept": "application/json,text/plain,*/*",
        "Accept-Encoding": "identity",
    }


def normalize_form(form: str) -> str:
    return (form or "").strip().upper()


def is_watched_form(form: str) -> bool:
    value = normalize_form(form)
    if value in ETF_FORMS or value.replace(" ", "") in ETF_FORMS:
        return True
    compact = value.replace(" ", "")
    return any(compact.startswith(prefix) for prefix in WATCH_PREFIXES)


def filing_url(cik: str, accession: str, primary: str = "") -> str:
    cik_num = str(int(cik)) if cik and cik.isdigit() else cik.lstrip("0")
    acc = accession.replace("-", "")
    if primary:
        return f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc}/{primary}"
    return f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{acc}/{accession}-index.html"


def collect_submissions(headers: dict[str, str]) -> list[dict[str, str]]:
    data = fetch_json(SUBMISSIONS_URL, headers=headers)
    if not isinstance(data, dict):
        log("SEC submissions fetch failed")
        return []
    recent = (data.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    accessions = recent.get("accessionNumber") or []
    dates = recent.get("filingDate") or []
    primaries = recent.get("primaryDocument") or []
    out: list[dict[str, str]] = []
    for i, form in enumerate(forms):
        if not is_watched_form(form):
            continue
        accession = accessions[i] if i < len(accessions) else ""
        if not accession:
            continue
        primary = primaries[i] if i < len(primaries) else ""
        out.append(
            {
                "accession": accession,
                "form": form,
                "date": dates[i] if i < len(dates) else "",
                "entity": data.get("name") or "SIVERS SEMICONDUCTORS AB/ADR",
                "url": filing_url(CIK, accession, primary),
                "source": "submissions",
            }
        )
    return out


def _efts_hits(data: Any) -> list[dict[str, str]]:
    hits = ((data.get("hits") or {}).get("hits")) or []
    out: list[dict[str, str]] = []
    seen_acc: set[str] = set()
    for hit in hits:
        src = hit.get("_source") or {}
        form = src.get("form") or ""
        if not is_watched_form(form):
            continue
        accession = src.get("adsh") or ""
        if not accession or accession in seen_acc:
            continue
        seen_acc.add(accession)
        ciks = src.get("ciks") or [CIK]
        names = src.get("display_names") or []
        file_id = hit.get("_id") or ""
        primary = file_id.split(":", 1)[1] if ":" in file_id else ""
        out.append(
            {
                "accession": accession,
                "form": form,
                "date": src.get("file_date") or "",
                "entity": names[0] if names else "",
                "url": filing_url(str(ciks[0]), accession, primary),
                "source": "efts",
            }
        )
    return out


def collect_efts(headers: dict[str, str]) -> list[dict[str, str]]:
    merged: dict[str, dict[str, str]] = {}
    for url in EFTS_QUERIES:
        data = fetch_json(url, headers=headers, timeout=30)
        if not isinstance(data, dict):
            log(f"SEC full-text search fetch failed: {url}")
            time.sleep(0.2)
            continue
        for item in _efts_hits(data):
            merged[item["accession"]] = item
        time.sleep(0.2)
    return list(merged.values())


def merge_filings(*groups: list[dict[str, str]]) -> list[dict[str, str]]:
    merged: dict[str, dict[str, str]] = {}
    for group in groups:
        for item in group:
            merged[item["accession"]] = item
    return sorted(merged.values(), key=lambda x: x.get("date") or "", reverse=True)


def format_filing(item: dict[str, str]) -> str:
    entity = item.get("entity") or "unknown"
    return f"{item.get('form')} {item.get('date')} {entity}\n{item.get('url')}"


def run(test: bool = False) -> str:
    headers = sec_headers()
    if headers is None:
        return "SEC EDGAR: SEC_USER_AGENT missing"
    submissions = collect_submissions(headers)
    time.sleep(0.2)
    efts = collect_efts(headers)
    filings = merge_filings(submissions, efts)
    preview = filings[:8]
    form_counts: dict[str, int] = {}
    for item in filings:
        form_counts[item["form"]] = form_counts.get(item["form"], 0) + 1
    counts = ", ".join(f"{form} {n}" for form, n in sorted(form_counts.items()))
    lines = [f"SEC EDGAR watched filings: {len(filings)} ({counts})"]
    if preview:
        lines.extend(format_filing(item) for item in preview)
    else:
        lines.append("No watched forms in the latest pull")
    summary = "\n".join(lines)
    if test:
        log(summary)
        return summary

    state = load_state()
    section = state.setdefault("sec_edgar", {})
    seen = set(section.get("seen") or [])
    current_ids = [item["accession"] for item in filings]
    if not section.get("seeded"):
        section["seeded"] = True
        section["seen"] = sorted(set(current_ids) | seen)
        save_state(state)
        log("SEC EDGAR seeded; no alert on first snapshot")
        return summary

    new_items = [item for item in filings if item["accession"] not in seen]
    section["seen"] = sorted(seen | set(current_ids))
    save_state(state)
    if new_items:
        body = "SEC new filing(s)\n" + "\n\n".join(format_filing(item) for item in new_items)
        send_telegram(body)
        log(body)
    else:
        log("SEC EDGAR: no new watched filings")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor SEC EDGAR filings")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()
    try:
        run(test=args.test)
    except Exception as exc:
        log(f"SEC EDGAR error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
