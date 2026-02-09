from __future__ import annotations

import datetime as dt
from typing import Dict, List, Set, Tuple

import requests
from bs4 import BeautifulSoup

from .common import clean_text, guess_datetime_from_url, parse_datetime
from .html_adapter import fetch as fetch_html
from .models import RawItem, SourceResult


def _fetch_sitemap_entries(
    sitemap_url: str,
    headers: Dict[str, str],
    max_depth: int = 2,
    max_urls: int = 300,
    _depth: int = 0,
    _seen: Set[str] = None,
) -> List[Tuple[str, str]]:
    if _seen is None:
        _seen = set()

    if sitemap_url in _seen:
        return []
    _seen.add(sitemap_url)

    if _depth > max_depth:
        return []

    try:
        resp = requests.get(sitemap_url, headers=headers, timeout=15)
        if resp.status_code >= 400:
            return []
    except Exception:
        return []

    soup = BeautifulSoup(resp.text, "xml")
    out: List[Tuple[str, str]] = []

    if soup.find("sitemapindex"):
        for node in soup.find_all("sitemap"):
            loc_node = node.find("loc")
            if not loc_node:
                continue
            nested = loc_node.get_text(strip=True)
            out.extend(
                _fetch_sitemap_entries(
                    nested,
                    headers=headers,
                    max_depth=max_depth,
                    max_urls=max_urls,
                    _depth=_depth + 1,
                    _seen=_seen,
                )
            )
            if len(out) >= max_urls:
                return out[:max_urls]
        return out[:max_urls]

    for node in soup.find_all("url"):
        loc_node = node.find("loc")
        if not loc_node:
            continue
        loc = loc_node.get_text(strip=True)
        lastmod = ""
        lm_node = node.find("lastmod")
        if lm_node:
            lastmod = lm_node.get_text(strip=True)
        out.append((loc, lastmod))
        if len(out) >= max_urls:
            break

    return out[:max_urls]


def fetch(source: Dict[str, str], now_utc=None) -> SourceResult:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ai-daily-brief/1.0)"}
    sitemap_url = source.get("sitemap_url", "").strip()
    if not sitemap_url:
        return fetch_html(source, now_utc=now_utc)

    entries = _fetch_sitemap_entries(
        sitemap_url=sitemap_url,
        headers=headers,
        max_depth=int(source.get("sitemap_max_depth", 2)),
        max_urls=int(source.get("max_links", 120)),
    )

    now = now_utc or dt.datetime.now(dt.timezone.utc)
    recent_days = int(source.get("sitemap_recent_days", 7))
    recent_cutoff = now - dt.timedelta(days=recent_days)

    items: List[RawItem] = []
    for loc, lastmod in entries:
        published = parse_datetime(lastmod, now_utc=now)
        if published is None:
            published = guess_datetime_from_url(loc)

        # sitemap 默认仅保留最近 recent_days，避免过大
        if published is not None and published < recent_cutoff:
            continue

        slug = loc.rstrip("/").split("/")[-1].replace("-", " ")
        title = clean_text(slug, max_len=180)
        if len(title) < 6:
            continue

        items.append(
            RawItem(
                source_id=source["id"],
                source_name=source["name"],
                source_homepage=source["homepage"],
                title=title,
                url=loc,
                published_at=published.isoformat() if published else lastmod,
                summary="",
                heat="",
                raw_meta={"adapter": "sitemap", "lastmod": lastmod},
            )
        )

    # 合并首页抓取结果，以提高标题质量
    html_result = fetch_html(source, now_utc=now)
    merged_by_url = {}
    for item in items + html_result.items:
        merged_by_url[item.url] = item

    merged_items = list(merged_by_url.values())[: int(source.get("max_links", 120))]
    status = "ok" if merged_items else "empty"

    return SourceResult(
        source_id=source["id"],
        source_name=source["name"],
        items=merged_items,
        status=status,
        note="sitemap+html" if merged_items else "sitemap_empty",
    )
