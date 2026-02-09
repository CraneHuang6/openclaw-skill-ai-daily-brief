from __future__ import annotations

from typing import Dict, List, Tuple
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from .common import (
    absolutize_url,
    clean_text,
    extract_date_from_text,
    guess_datetime_from_url,
    parse_datetime,
)
from .models import RawItem, SourceResult

DEFAULT_PATTERNS = [
    "/blog",
    "/post",
    "/posts",
    "/news",
    "/research",
    "/article",
    "/p/",
    "/wiki",
]


def _extract_candidate_links(source: Dict[str, str], html_text: str, now_utc=None) -> List[Tuple[str, str, str]]:
    soup = BeautifulSoup(html_text, "html.parser")
    homepage = source["homepage"]
    host = urlparse(homepage).netloc
    allow_external = bool(source.get("allow_external", False))
    patterns = source.get("link_patterns", DEFAULT_PATTERNS)
    max_links = int(source.get("max_links", 80))

    out: List[Tuple[str, str, str]] = []
    seen = set()
    for anchor in soup.find_all("a", href=True):
        href = absolutize_url(homepage, anchor.get("href", ""))
        if not href:
            continue

        href_host = urlparse(href).netloc
        if not allow_external and href_host != host:
            continue

        title = clean_text(anchor.get_text(" ", strip=True), max_len=220)
        if len(title) < int(source.get("min_title_length", 4)):
            continue

        href_lower = href.lower()
        if not any(token in href_lower for token in patterns):
            # 允许少量无模式匹配但明显是文章卡片的条目
            parent_text = clean_text(anchor.parent.get_text(" ", strip=True), max_len=260)
            if not extract_date_from_text(parent_text, now_utc=now_utc):
                continue

        context = clean_text(anchor.parent.get_text(" ", strip=True), max_len=280)
        key = (href, title)
        if key in seen:
            continue
        seen.add(key)
        out.append((title, href, context))

        if len(out) >= max_links:
            break

    return out


def _extract_detail_date_and_summary(
    url: str,
    allow_header_last_modified_fallback: bool = False,
) -> Tuple[str, str, str, str]:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ai-daily-brief/1.0)"}
    try:
        resp = requests.get(url, headers=headers, timeout=12)
        if resp.status_code >= 400:
            return "", "", "", ""
    except Exception:
        return "", "", "", ""

    soup = BeautifulSoup(resp.text, "html.parser")
    body_text = clean_text(soup.get_text(" ", strip=True), max_len=1500)

    # date from time/meta/body
    date_value = ""
    date_source = ""
    date_confidence = ""
    time_node = soup.find("time")
    if time_node:
        date_value = time_node.get("datetime") or time_node.get_text(" ", strip=True)
        date_source = "time_tag"
        date_confidence = "exact"

    if not date_value:
        for meta in soup.find_all("meta"):
            key = ((meta.get("property") or "") + " " + (meta.get("name") or "")).lower()
            if any(token in key for token in ["date", "time", "published", "updated", "modified"]):
                content = meta.get("content") or ""
                if content.strip():
                    date_value = content.strip()
                    date_source = "meta"
                    date_confidence = "exact"
                    break

    if not date_value:
        guessed = extract_date_from_text(body_text)
        if guessed is not None:
            date_value = guessed.isoformat()
            date_source = "text"
            date_confidence = "approx_inferred"

    if not date_value and allow_header_last_modified_fallback:
        header_value = (resp.headers.get("Last-Modified") or "").strip()
        parsed_header = parse_datetime(header_value)
        if parsed_header is not None:
            date_value = parsed_header.isoformat()
            date_source = "http_last_modified"
            date_confidence = "approx_header"

    summary = ""
    p = soup.find("p")
    if p:
        summary = clean_text(p.get_text(" ", strip=True), max_len=300)

    return date_value, summary, date_source, date_confidence


def fetch(source: Dict[str, str], now_utc=None) -> SourceResult:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ai-daily-brief/1.0)"}
    try:
        resp = requests.get(source["homepage"], headers=headers, timeout=18)
        if resp.status_code >= 400:
            return SourceResult(
                source_id=source["id"],
                source_name=source["name"],
                items=[],
                status="error",
                error=f"http_{resp.status_code}",
            )
    except Exception as exc:
        return SourceResult(
            source_id=source["id"],
            source_name=source["name"],
            items=[],
            status="error",
            error=str(exc),
        )

    links = _extract_candidate_links(source, resp.text, now_utc=now_utc)
    items: List[RawItem] = []

    detail_fetch_limit = int(source.get("detail_fetch_limit", 8))
    details_fetched = 0
    allow_header_last_modified = bool(source.get("allow_header_last_modified_fallback", False))

    for title, url, context in links:
        published_source = ""
        published_confidence = ""
        guessed_from_text = extract_date_from_text(context, now_utc=now_utc)
        guessed_from_url = None
        guessed_dt = guessed_from_text
        if guessed_dt is None:
            guessed_from_url = guess_datetime_from_url(url)
            guessed_dt = guessed_from_url

        published_text = guessed_dt.isoformat() if guessed_dt else ""
        if guessed_from_text is not None:
            published_source = "text"
            published_confidence = "approx_inferred"
        elif guessed_from_url is not None:
            published_source = "url_guess"
            published_confidence = "approx_inferred"
        summary = context

        if not published_text and details_fetched < detail_fetch_limit:
            d_date, d_summary, d_source, d_confidence = _extract_detail_date_and_summary(
                url,
                allow_header_last_modified_fallback=allow_header_last_modified,
            )
            if d_date:
                published_text = d_date
                published_source = d_source
                published_confidence = d_confidence
            if d_summary:
                summary = d_summary
            details_fetched += 1

        items.append(
            RawItem(
                source_id=source["id"],
                source_name=source["name"],
                source_homepage=source["homepage"],
                title=title,
                url=url,
                published_at=published_text,
                summary=clean_text(summary, max_len=350),
                heat="",
                raw_meta={
                    "adapter": "html",
                    "published_at_source": published_source,
                    "published_at_confidence": published_confidence,
                },
            )
        )

    return SourceResult(
        source_id=source["id"],
        source_name=source["name"],
        items=items,
        status="ok" if items else "empty",
        note="" if items else "no_candidate_links",
    )
