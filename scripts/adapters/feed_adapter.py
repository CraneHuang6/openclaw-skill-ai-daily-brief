from __future__ import annotations

from typing import Dict, List

import requests
from bs4 import BeautifulSoup

from .common import absolutize_url, clean_text
from .models import RawItem, SourceResult


def parse_feed_text(feed_text: str, source: Dict[str, str]) -> List[RawItem]:
    soup = BeautifulSoup(feed_text, "xml")
    entries = soup.find_all(["item", "entry"])

    out: List[RawItem] = []
    for entry in entries:
        title_node = entry.find("title")
        title = clean_text(title_node.get_text(" ", strip=True) if title_node else "")
        if not title:
            continue

        link = ""
        link_node = entry.find("link")
        if link_node is not None:
            link = link_node.get("href") or link_node.get_text(strip=True)
        link = absolutize_url(source.get("homepage", ""), link)
        if not link:
            continue

        date = ""
        for tag_name in ("pubDate", "published", "updated", "dc:date", "date"):
            node = entry.find(tag_name)
            if node and node.get_text(strip=True):
                date = node.get_text(strip=True)
                break

        summary = ""
        for tag_name in ("summary", "description", "content", "content:encoded"):
            node = entry.find(tag_name)
            if node and node.get_text(strip=True):
                summary = clean_text(node.get_text(" ", strip=True), max_len=900)
                break

        out.append(
            RawItem(
                source_id=source["id"],
                source_name=source["name"],
                source_homepage=source["homepage"],
                title=title,
                url=link,
                published_at=date,
                summary=summary,
                heat="",
                raw_meta={"adapter": "feed", "feed_url": source.get("feed_url", "")},
            )
        )

    max_items = int(source.get("max_items", 120))
    return out[:max_items]


def fetch(source: Dict[str, str], now_utc=None) -> SourceResult:
    feed_url = source.get("feed_url", "")
    if not feed_url:
        return SourceResult(
            source_id=source["id"],
            source_name=source["name"],
            items=[],
            status="error",
            error="missing_feed_url",
        )

    headers = {"User-Agent": "Mozilla/5.0 (compatible; ai-daily-brief/1.0)"}
    try:
        resp = requests.get(feed_url, headers=headers, timeout=18)
        if resp.status_code >= 400:
            return SourceResult(
                source_id=source["id"],
                source_name=source["name"],
                items=[],
                status="error",
                error=f"http_{resp.status_code}",
            )

        items = parse_feed_text(resp.text, source)
        status = "ok" if items else "empty"
        note = "" if items else "feed_parsed_but_empty"
        return SourceResult(
            source_id=source["id"],
            source_name=source["name"],
            items=items,
            status=status,
            note=note,
        )
    except Exception as exc:
        return SourceResult(
            source_id=source["id"],
            source_name=source["name"],
            items=[],
            status="error",
            error=str(exc),
        )
