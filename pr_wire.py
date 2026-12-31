"""Backup news-wire monitor for Sivers Semiconductors releases."""

from __future__ import annotations

import argparse
import html
import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

from common import BROWSER_UA, fetch_text, load_state, log, london_now, save_state, send_telegram

QUERY = "Sivers"
PRN_FEEDS = [
    "https://www.prnewswire.com/rss/news-releases-list.rss",
    "https://www.prnewswire.com/rss/business-technology-latest-news/business-technology-latest-news-list.rss",
    "https://www.prnewswire.com/rss/telecommunications-latest-news/telecommunications-latest-news-list.rss",
    "https://www.prnewswire.com/rss/financial-services-latest-news/financial-services-latest-news-list.rss",
]
GNW_FEEDS = [
    "https://www.globenewswire.com/RssFeed/keyword/Sivers%20Semiconductors",
    "https://www.globenewswire.com/AtomFeed/keyword/Sivers%20Semiconductors",
]
GNW_SEARCH = "https://www.globenewswire.com/search/keyword/Sivers%20Semiconductors"
CISION_RSS = "https://news.cision.com/sivers-semiconductors/ListItems?format=rss"
SEEN_CAP = 400
FEED_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, names: tuple[str, ...]) -> str:
    for child in list(node):
        if _local(child.tag) in names:
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href")
            if href:
                return href.strip()
    return ""


def parse_feed(xml_text: str, source: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        log(f"{source} XML parse failed: {exc}")
        return items
    for node in root.iter():
        if _local(node.tag) not in {"item", "entry"}:
            continue
        title = html.unescape(_child_text(node, ("title",)))
        link = _child_text(node, ("link", "id"))
        if not link:
            for child in list(node):
                if _local(child.tag) == "link" and child.attrib.get("href"):
                    link = child.attrib["href"]
                    break
        summary = html.unescape(_child_text(node, ("description", "summary", "content")))
        blob = f"{title} {summary}"
        if QUERY.lower() not in blob.lower():
            continue
        if not link:
            continue
        items.append({"title": title, "url": link, "source": source})
    return items


def parse_gnw_search(page: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    parts = re.split(r'<div class="mainLink">', page)
    for part in parts[1:]:
        match = re.search(r'href="(/news-release/[^"]+)"[^>]*>(.*?)</a>', part, flags=re.I | re.S)
        if not match:
            continue
        path, raw_title = match.group(1), match.group(2)
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_title))
        title = re.sub(r"\s+", " ", title).strip()
        snippet_match = re.search(r'<div class="newsTxt">(.*?)</div>', part, flags=re.I | re.S)
        snippet = ""
        if snippet_match:
            snippet = html.unescape(re.sub(r"<[^>]+>", " ", snippet_match.group(1)))
            snippet = re.sub(r"\s+", " ", snippet).strip()
        blob = f"{title} {snippet}".lower()
        if "sivers" not in blob:
            continue
        url = urljoin("https://www.globenewswire.com", path)
        if url in seen:
            continue
        seen.add(url)
        items.append({"title": title or url, "url": url, "source": "GlobeNewswire search"})
    return items


def collect_releases() -> list[dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for url in PRN_FEEDS:
        text = fetch_text(url, headers=FEED_HEADERS)
        if not text:
            log(f"PR Newswire feed failed: {url}")
            continue
        source = "PR Newswire"
        for item in parse_feed(text, source):
            found[item["url"]] = item
    for url in GNW_FEEDS:
        text = fetch_text(url, headers=FEED_HEADERS)
        if not text:
            log(f"GlobeNewswire feed failed: {url}")
            continue
        source = "GlobeNewswire Atom" if "Atom" in url else "GlobeNewswire RSS"
        # Keyword feeds may already be filtered; still keep Sivers matches,
        # and if the feed is empty the search page covers it.
        parsed = parse_feed(text, source)
        if not parsed:
            # If the keyword feed has items that omitted the query in title,
            # include every item from a keyword-specific feed.
            try:
                root = ET.fromstring(text)
            except ET.ParseError:
                root = None
            if root is not None:
                for node in root.iter():
                    if _local(node.tag) not in {"item", "entry"}:
                        continue
                    title = html.unescape(_child_text(node, ("title",)))
                    link = _child_text(node, ("link", "id"))
                    if link:
                        parsed.append({"title": title, "url": link, "source": source})
        for item in parsed:
            found[item["url"]] = item
    page = fetch_text(GNW_SEARCH, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"})
    if page:
        for item in parse_gnw_search(page):
            found[item["url"]] = item
    else:
        log("GlobeNewswire search page failed")
    cision = fetch_text(CISION_RSS, headers=FEED_HEADERS)
    if cision:
        # Company newsroom backup: Sivers releases also land on PR Newswire,
        # whose HTML search is Cloudflare-blocked and whose RSS is a short window.
        for item in parse_feed(cision, "Cision"):
            found[item["url"]] = item
        if not any(item["source"] == "Cision" for item in found.values()):
            try:
                root = ET.fromstring(cision)
            except ET.ParseError:
                root = None
            if root is not None:
                for node in root.iter():
                    if _local(node.tag) not in {"item", "entry"}:
                        continue
                    title = html.unescape(_child_text(node, ("title",)))
                    link = _child_text(node, ("link", "id"))
                    if link:
                        found[link] = {"title": title, "url": link, "source": "Cision"}
    else:
        log("Cision RSS failed")
    return list(found.values())


def in_window() -> bool:
    now = london_now()
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 7 * 60 <= minutes <= 22 * 60


def run(test: bool = False, force: bool = False) -> str:
    if not test and not force and not in_window():
        log("pr_wire outside weekday 07:00-22:00 UK; skipping")
        return "News wire skipped (outside window)"
    releases = collect_releases()
    lines = [f"News wire hits: {len(releases)}"]
    for item in releases[:8]:
        lines.append(f"- {item['source']}: {item['title']}\n  {item['url']}")
    if not releases:
        lines.append("No matching releases in the current feeds")
    summary = "\n".join(lines)
    if test:
        log(summary)
        return summary

    state = load_state()
    section = state.setdefault("pr_wire", {})
    seen = list(section.get("seen") or [])
    seen_set = set(seen)
    urls = [item["url"] for item in releases]
    if not section.get("seeded"):
        section["seeded"] = True
        section["seen"] = (seen + [u for u in urls if u not in seen_set])[-SEEN_CAP:]
        save_state(state)
        log("News wire seeded; no alert on first snapshot")
        return summary

    new_items = [item for item in releases if item["url"] not in seen_set]
    for item in new_items:
        seen.append(item["url"])
    section["seen"] = seen[-SEEN_CAP:]
    save_state(state)
    if new_items:
        body = "News wire\n" + "\n\n".join(
            f"{item['source']}: {item['title']}\n{item['url']}" for item in new_items
        )
        send_telegram(body)
        log(body)
    else:
        log("News wire: no unseen releases")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Poll PR Newswire and GlobeNewswire")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        run(test=args.test, force=args.force)
    except Exception as exc:
        log(f"pr_wire error: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
