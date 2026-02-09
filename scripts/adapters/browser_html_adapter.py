from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
from typing import Dict, List

from .common import SHANGHAI_TZ, clean_text, extract_date_from_text, guess_datetime_from_url
from .html_adapter import fetch as fetch_html
from .models import RawItem, SourceResult


def _extract_payload(output: str) -> Dict[str, object]:
    text = (output or "").strip()
    if not text:
        return {}

    lines = [line.strip() for line in text.splitlines() if line.strip()]

    # 场景1：每行可能是 JSON，或“被引号包裹的 JSON 字符串”
    for candidate in reversed(lines):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            continue

    # 场景2：输出混杂日志，尝试提取最大 JSON 片段
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            inner = text[start : end + 1]
            parsed = json.loads(inner)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}

    return {}


def _fetch_with_agent_browser(source: Dict[str, str], now_utc=None) -> List[RawItem]:
    browser_bin = shutil.which("agent-browser")
    if not browser_bin:
        raise RuntimeError("agent-browser not installed")

    js = (
        'JSON.stringify((() => {'
        'const links = Array.from(document.querySelectorAll("a")).slice(0, 500).map(a => {'
        'const c = a.closest("article,li,div,section");'
        'return {href: a.href || "", text: (a.innerText || "").trim(), context: c ? (c.innerText || "").slice(0, 260) : ""};'
        '});'
        'const times = Array.from(document.querySelectorAll("time")).map(t => t.getAttribute("datetime") || t.innerText || "");'
        'const metas = Array.from(document.querySelectorAll("meta")).filter(m => {'
        'const p = ((m.getAttribute("property") || "") + " " + (m.getAttribute("name") || "")).toLowerCase();'
        'return /date|time|published|updated|modified/.test(p);'
        '}).map(m => m.getAttribute("content") || "");'
        'const bodyText = (document.body && document.body.innerText) ? document.body.innerText : "";'
        'return {title: document.title || "", links, times, metas, body_text: bodyText};'
        '})())'
    )

    open_cmd = [browser_bin, "open", source["homepage"]]
    eval_cmd = [browser_bin, "eval", js]
    close_cmd = [browser_bin, "close"]

    open_proc = subprocess.run(open_cmd, capture_output=True, text=True, timeout=35)
    if open_proc.returncode != 0:
        raise RuntimeError(f"agent-browser open failed: {(open_proc.stderr or open_proc.stdout).strip()}")

    try:
        eval_proc = subprocess.run(eval_cmd, capture_output=True, text=True, timeout=40)
    finally:
        subprocess.run(close_cmd, capture_output=True, text=True, timeout=15)

    if eval_proc.returncode != 0:
        raise RuntimeError(f"agent-browser eval failed: {(eval_proc.stderr or eval_proc.stdout).strip()}")

    payload = _extract_payload(eval_proc.stdout)
    if not payload:
        raise RuntimeError("agent-browser eval returned no parsable JSON")

    if source.get("mode") == "recent_7d_log":
        return _extract_recent_7d_log_items(payload=payload, source=source, now_utc=now_utc)

    links = payload.get("links", [])
    global_dates = payload.get("times", []) + payload.get("metas", [])

    fallback_date = None
    for candidate in global_dates:
        parsed = extract_date_from_text(str(candidate), now_utc=now_utc)
        if parsed:
            fallback_date = parsed
            break

    out: List[RawItem] = []
    seen = set()
    max_links = int(source.get("max_links", 80))
    for link_obj in links:
        href = clean_text(str(link_obj.get("href", "")), max_len=500)
        title = clean_text(str(link_obj.get("text", "")), max_len=220)
        context = clean_text(str(link_obj.get("context", "")), max_len=300)

        if not href.startswith("http"):
            continue
        if len(title) < int(source.get("min_title_length", 4)):
            continue
        key = (href, title)
        if key in seen:
            continue
        seen.add(key)

        guessed = extract_date_from_text(context, now_utc=now_utc) or guess_datetime_from_url(href)
        if guessed is None and fallback_date is not None:
            guessed = fallback_date

        out.append(
            RawItem(
                source_id=source["id"],
                source_name=source["name"],
                source_homepage=source["homepage"],
                title=title,
                url=href,
                published_at=guessed.isoformat() if guessed else "",
                summary=context,
                heat="",
                raw_meta={"adapter": "agent-browser"},
            )
        )

        if len(out) >= max_links:
            break

    return out


def _extract_recent_7d_log_items(payload: Dict[str, object], source: Dict[str, str], now_utc=None) -> List[RawItem]:
    body_text = str(payload.get("body_text", "") or "")
    links = payload.get("links", [])
    if not isinstance(links, list):
        links = []

    if not body_text:
        return []

    now = now_utc or dt.datetime.now(dt.timezone.utc)
    now_local = now.astimezone(SHANGHAI_TZ)

    keywords = source.get("log_section_keywords", ["近 7 日更新日志", "近7日更新日志", "更新日志"])
    lower_text = body_text.lower()
    section_start = -1
    for keyword in keywords:
        idx = lower_text.find(str(keyword).lower())
        if idx >= 0:
            section_start = idx
            break
    section_text = body_text[section_start : section_start + 5000] if section_start >= 0 else body_text[:5000]

    # 支持 “2 月 7 日” 和 “2月7日”
    date_matches = re.findall(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", section_text)
    dates = []
    seen = set()
    for month_s, day_s in date_matches:
        key = (int(month_s), int(day_s))
        if key in seen:
            continue
        seen.add(key)
        dates.append(key)
        if len(dates) >= int(source.get("max_log_days", 8)):
            break

    if not dates:
        return []

    out: List[RawItem] = []
    for month, day in dates:
        year = now_local.year
        try:
            local_dt = dt.datetime(year, month, day, 0, 0, tzinfo=SHANGHAI_TZ)
        except ValueError:
            continue
        if local_dt > now_local + dt.timedelta(days=1):
            local_dt = dt.datetime(year - 1, month, day, 0, 0, tzinfo=SHANGHAI_TZ)
        published_dt = local_dt.astimezone(dt.timezone.utc)

        date_token1 = f"{month}月{day}日"
        date_token2 = f"{month} 月 {day} 日"

        matched_link = ""
        matched_title = ""
        matched_context = ""
        for link_obj in links:
            href = clean_text(str(link_obj.get("href", "")), max_len=500)
            text = clean_text(str(link_obj.get("text", "")), max_len=220)
            context = clean_text(str(link_obj.get("context", "")), max_len=320)
            if not href.startswith("http"):
                continue
            blob = f"{text} {context}"
            if date_token1 in blob or date_token2 in blob:
                matched_link = href
                matched_title = text
                matched_context = context
                break

        if not matched_link:
            matched_link = source["homepage"] + "#recent-7d-log"
        if not matched_title:
            matched_title = f"WaytoAGI 近7日更新日志（{month}月{day}日）"
        if not matched_context:
            matched_context = "来自 WaytoAGI 近7日更新日志。"

        out.append(
            RawItem(
                source_id=source["id"],
                source_name=source["name"],
                source_homepage=source["homepage"],
                title=matched_title,
                url=matched_link,
                published_at=published_dt.isoformat(),
                summary=matched_context,
                heat="",
                raw_meta={
                    "adapter": "agent-browser",
                    "mode": "recent_7d_log",
                    "published_at_source": "text",
                    "published_at_confidence": "approx_inferred",
                },
            )
        )

    return out


def fetch(source: Dict[str, str], now_utc=None) -> SourceResult:
    try:
        items = _fetch_with_agent_browser(source, now_utc=now_utc)
        if source.get("mode") == "recent_7d_log":
            return SourceResult(
                source_id=source["id"],
                source_name=source["name"],
                items=items,
                status="ok" if items else "empty",
                note="browser_recent_7d_log",
            )
        if items:
            return SourceResult(
                source_id=source["id"],
                source_name=source["name"],
                items=items,
                status="ok",
                note="browser_primary",
            )
    except Exception as exc:
        fallback = fetch_html(source, now_utc=now_utc)
        if fallback.status == "ok":
            fallback.note = f"browser_failed_fallback_html: {exc}"
            return fallback
        return SourceResult(
            source_id=source["id"],
            source_name=source["name"],
            items=fallback.items,
            status=fallback.status,
            error=fallback.error or str(exc),
            note=fallback.note or "browser_and_html_failed",
        )

    return fetch_html(source, now_utc=now_utc)
