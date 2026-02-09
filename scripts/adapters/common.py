from __future__ import annotations

import datetime as dt
import email.utils
import re
from typing import Iterable, List, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

SHANGHAI_TZ = dt.timezone(dt.timedelta(hours=8))
TRACKING_QUERY_PREFIXES = (
    "utm_",
    "spm",
    "from",
    "ref",
    "source",
    "igshid",
    "fbclid",
    "gclid",
    "mc_",
    "mkt_",
)


def clean_text(text: str, max_len: int = 400) -> str:
    normalized = re.sub(r"\s+", " ", (text or "")).strip()
    return normalized[:max_len]


def absolutize_url(base_url: str, href: str) -> str:
    if not href:
        return ""
    href = href.strip()
    if href.startswith("javascript:") or href.startswith("mailto:"):
        return ""
    return urljoin(base_url, href)


def canonicalize_url(raw_url: str, source_homepage: str = "") -> str:
    if not raw_url:
        return ""
    try:
        parsed = urlparse(raw_url)
        if parsed.scheme not in ("http", "https"):
            return ""

        # 修复异常 feed 链接，例如 localhost
        if parsed.hostname in ("localhost", "127.0.0.1") and source_homepage:
            home = urlparse(source_homepage)
            parsed = parsed._replace(scheme=home.scheme or "https", netloc=home.netloc)

        cleaned_query = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=False):
            key_l = key.lower()
            if key_l.startswith(TRACKING_QUERY_PREFIXES):
                continue
            cleaned_query.append((key, value))

        normalized = parsed._replace(
            query=urlencode(cleaned_query, doseq=True),
            fragment="",
            netloc=(parsed.netloc or "").lower(),
        )

        # 移除末尾 /（根路径保留）
        path = normalized.path or "/"
        if path != "/":
            path = path.rstrip("/")
        normalized = normalized._replace(path=path)

        return urlunparse(normalized)
    except Exception:
        return ""


def _parse_relative_time(text: str, now_utc: Optional[dt.datetime]) -> Optional[dt.datetime]:
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    t = text.strip().lower()

    m = re.search(r"(\d+)\s*(minute|min|mins|minutes)\s*ago", t)
    if m:
        return now - dt.timedelta(minutes=int(m.group(1)))

    m = re.search(r"(\d+)\s*(hour|hours|hr|hrs|h)\s*ago", t)
    if m:
        return now - dt.timedelta(hours=int(m.group(1)))

    m = re.search(r"(\d+)\s*(day|days|d)\s*ago", t)
    if m:
        return now - dt.timedelta(days=int(m.group(1)))

    m = re.search(r"(\d+)\s*小时前", t)
    if m:
        return now - dt.timedelta(hours=int(m.group(1)))

    m = re.search(r"(\d+)\s*分钟前", t)
    if m:
        return now - dt.timedelta(minutes=int(m.group(1)))

    m = re.search(r"(\d+)\s*天前", t)
    if m:
        return now - dt.timedelta(days=int(m.group(1)))

    if "昨天" in text:
        return now - dt.timedelta(days=1)

    if "刚刚" in text:
        return now

    return None


def parse_datetime(value: Optional[str], now_utc: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    if not value:
        return None

    text = str(value).strip()
    if not text:
        return None

    relative = _parse_relative_time(text, now_utc)
    if relative is not None:
        return relative.astimezone(dt.timezone.utc)

    # RFC2822 / email date
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
    except Exception:
        pass

    normalized = text.replace("Z", "+00:00")
    normalized = normalized.replace("T", " ")

    # ISO-like formats
    for candidate in (text, normalized):
        try:
            parsed = dt.datetime.fromisoformat(candidate)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
            return parsed.astimezone(dt.timezone.utc)
        except Exception:
            pass

    date_formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y年%m月%d日",
        "%b %d, %Y",
        "%B %d, %Y",
        "%d %b %Y",
        "%d %B %Y",
    ]

    for fmt in date_formats:
        try:
            parsed = dt.datetime.strptime(text, fmt)
            parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
            return parsed.astimezone(dt.timezone.utc)
        except Exception:
            continue

    # loose pattern: 2026年2月8日 10:20
    m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2}):(\d{1,2}))?", text)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour = int(m.group(4) or 0)
        minute = int(m.group(5) or 0)
        parsed = dt.datetime(year, month, day, hour, minute, tzinfo=SHANGHAI_TZ)
        return parsed.astimezone(dt.timezone.utc)

    return None


def extract_date_from_text(text: str, now_utc: Optional[dt.datetime] = None) -> Optional[dt.datetime]:
    if not text:
        return None

    patterns = [
        r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?",
        r"\d{4}/\d{2}/\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?",
        r"\d{4}年\d{1,2}月\d{1,2}日(?:\s*\d{1,2}:\d{1,2})?",
        r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s*\d{4}\b",
        r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\b",
        r"\d+\s*(?:hours?|hrs?|h)\s*ago",
        r"\d+\s*小时前",
        r"\d+\s*(?:minutes?|mins?)\s*ago",
        r"\d+\s*分钟前",
        r"\d+\s*(?:days?|d)\s*ago",
        r"\d+\s*天前",
        r"昨天",
        r"刚刚",
    ]

    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if not m:
            continue
        parsed = parse_datetime(m.group(0), now_utc=now_utc)
        if parsed is not None:
            return parsed

    return None


def guess_datetime_from_url(url: str) -> Optional[dt.datetime]:
    if not url:
        return None

    # /2026/02/07/ slug
    m = re.search(r"/(20\d{2})/(\d{1,2})/(\d{1,2})(?:/|$)", url)
    if m:
        year, month, day = map(int, m.groups())
        return dt.datetime(year, month, day, tzinfo=SHANGHAI_TZ).astimezone(dt.timezone.utc)

    # /2026-02-07/ or 2026_02_07
    m = re.search(r"(20\d{2})[-_/](\d{1,2})[-_/](\d{1,2})", url)
    if m:
        year, month, day = map(int, m.groups())
        return dt.datetime(year, month, day, tzinfo=SHANGHAI_TZ).astimezone(dt.timezone.utc)

    return None


def keyword_hits(text: str, keywords: Iterable[str]) -> List[str]:
    haystack = (text or "").lower()
    hits = []
    for keyword in keywords:
        token = keyword.strip().lower()
        if not token:
            continue
        if token in haystack:
            hits.append(keyword)
    return hits


def parse_heat_score(heat_text: str) -> float:
    if not heat_text:
        return 0.0
    nums = re.findall(r"\d+(?:\.\d+)?", heat_text.replace(",", ""))
    if not nums:
        return 0.0
    try:
        value = float(nums[0])
    except Exception:
        return 0.0

    # 压缩映射到 [0,100]
    if value <= 100:
        return value
    if value <= 1000:
        return min(100.0, 20 + value / 20.0)
    return min(100.0, 70 + value / 1000.0)


def to_cn_time_string(utc_dt: dt.datetime) -> str:
    local = utc_dt.astimezone(SHANGHAI_TZ)
    return local.strftime("%Y-%m-%d %H:%M")
