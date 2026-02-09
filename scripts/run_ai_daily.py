#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters import get_adapter  # noqa: E402
from adapters.common import (  # noqa: E402
    SHANGHAI_TZ,
    canonicalize_url,
    clean_text,
    guess_datetime_from_url,
    keyword_hits,
    parse_datetime,
    parse_heat_score,
    to_cn_time_string,
)


def str2bool(value: str) -> bool:
    v = str(value).strip().lower()
    if v in {"1", "true", "yes", "y", "on"}:
        return True
    if v in {"0", "false", "no", "n", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"invalid boolean value: {value}")


def effective_mark_reported(mode: str, mark_reported: bool) -> bool:
    if mode == "scheduled":
        return True
    return bool(mark_reported)


def load_structured_config(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(text)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件不是对象: {path}")
    return data


def ensure_db_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS items (
            item_hash TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            canonical_url TEXT NOT NULL,
            published_at_utc TEXT,
            published_at_confidence TEXT NOT NULL DEFAULT 'exact',
            published_at_source TEXT NOT NULL DEFAULT 'time_tag',
            summary TEXT,
            heat TEXT,
            raw_meta_json TEXT NOT NULL,
            first_seen_at_utc TEXT NOT NULL,
            last_seen_at_utc TEXT NOT NULL,
            last_reported_run_id TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_items_published
            ON items(published_at_utc);

        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            started_at_utc TEXT NOT NULL,
            finished_at_utc TEXT,
            status TEXT NOT NULL,
            window_hours INTEGER NOT NULL,
            fetched_total INTEGER NOT NULL DEFAULT 0,
            in_window_total INTEGER NOT NULL DEFAULT 0,
            selected_total INTEGER NOT NULL DEFAULT 0,
            report_path TEXT,
            note TEXT
        );

        CREATE TABLE IF NOT EXISTS source_health (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            status TEXT NOT NULL,
            fetched_count INTEGER NOT NULL DEFAULT 0,
            in_window_count INTEGER NOT NULL DEFAULT 0,
            ranked_count INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            note TEXT,
            recorded_at_utc TEXT NOT NULL
        );
        """
    )

    # 旧库升级：补齐新增列
    columns = {row[1] for row in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "published_at_confidence" not in columns:
        conn.execute("ALTER TABLE items ADD COLUMN published_at_confidence TEXT NOT NULL DEFAULT 'exact'")
    if "published_at_source" not in columns:
        conn.execute("ALTER TABLE items ADD COLUMN published_at_source TEXT NOT NULL DEFAULT 'time_tag'")
    conn.commit()


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def to_utc_iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat()


def parse_now_override(now_text: str) -> dt.datetime:
    parsed = parse_datetime(now_text)
    if parsed is None:
        raise ValueError(f"无法解析 --now: {now_text}")
    return parsed


def normalize_item(raw_item, source: Dict[str, Any], now_utc: dt.datetime) -> Optional[Dict[str, Any]]:
    title = clean_text(getattr(raw_item, "title", ""), max_len=240)
    if len(title) < 4:
        return None

    source_homepage = source.get("homepage", "")
    url = canonicalize_url(getattr(raw_item, "url", ""), source_homepage=source_homepage)
    if not url:
        return None

    published_text = getattr(raw_item, "published_at", "") or ""
    raw_meta = getattr(raw_item, "raw_meta", {})
    if not isinstance(raw_meta, dict):
        raw_meta = {}
    published_at_source = clean_text(str(raw_meta.get("published_at_source", "")), max_len=64)
    published_at_confidence = clean_text(str(raw_meta.get("published_at_confidence", "")), max_len=64)

    published_dt = parse_datetime(published_text, now_utc=now_utc)
    if published_dt is None:
        guessed_dt = guess_datetime_from_url(url)
        if guessed_dt is not None:
            published_dt = guessed_dt
            if not published_at_source:
                published_at_source = "url_guess"
            if not published_at_confidence:
                published_at_confidence = "approx_inferred"
    else:
        if not published_at_source:
            published_at_source = "time_tag"
        if not published_at_confidence:
            published_at_confidence = "exact"

    if not published_at_source:
        published_at_source = "time_tag"
    if not published_at_confidence:
        published_at_confidence = "exact" if published_dt is not None else "approx_inferred"

    summary = clean_text(getattr(raw_item, "summary", ""), max_len=900)
    heat = clean_text(getattr(raw_item, "heat", ""), max_len=100)

    canonical_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
    raw_meta["published_at_source"] = published_at_source
    raw_meta["published_at_confidence"] = published_at_confidence

    return {
        "item_hash": canonical_hash,
        "source_id": source["id"],
        "source_name": source["name"],
        "title": title,
        "url": url,
        "canonical_url": url,
        "published_at_dt": published_dt,
        "published_at_utc": to_utc_iso(published_dt) if published_dt else None,
        "published_at_confidence": published_at_confidence,
        "published_at_source": published_at_source,
        "summary": summary,
        "heat": heat,
        "raw_meta_json": json.dumps(raw_meta, ensure_ascii=False, separators=(",", ":")),
    }


def get_existing_item_state(conn: sqlite3.Connection, item_hash: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT first_seen_at_utc, last_reported_run_id FROM items WHERE item_hash = ?",
        (item_hash,),
    ).fetchone()
    if row is None:
        return {"exists": False, "last_reported_run_id": None}
    return {
        "exists": True,
        "last_reported_run_id": row[1],
    }


def upsert_item(conn: sqlite3.Connection, normalized: Dict[str, Any], now_utc: dt.datetime) -> None:
    now_iso = to_utc_iso(now_utc)
    conn.execute(
        """
        INSERT INTO items (
            item_hash,
            source_id,
            source_name,
            title,
            url,
            canonical_url,
            published_at_utc,
            published_at_confidence,
            published_at_source,
            summary,
            heat,
            raw_meta_json,
            first_seen_at_utc,
            last_seen_at_utc,
            last_reported_run_id
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT(item_hash) DO UPDATE SET
            source_id = excluded.source_id,
            source_name = excluded.source_name,
            title = CASE
                WHEN length(excluded.title) > length(items.title) THEN excluded.title
                ELSE items.title
            END,
            url = excluded.url,
            canonical_url = excluded.canonical_url,
            published_at_utc = COALESCE(excluded.published_at_utc, items.published_at_utc),
            published_at_confidence = CASE
                WHEN excluded.published_at_utc IS NOT NULL THEN excluded.published_at_confidence
                ELSE items.published_at_confidence
            END,
            published_at_source = CASE
                WHEN excluded.published_at_utc IS NOT NULL THEN excluded.published_at_source
                ELSE items.published_at_source
            END,
            summary = CASE
                WHEN excluded.summary <> '' THEN excluded.summary
                ELSE items.summary
            END,
            heat = CASE
                WHEN excluded.heat <> '' THEN excluded.heat
                ELSE items.heat
            END,
            raw_meta_json = excluded.raw_meta_json,
            last_seen_at_utc = excluded.last_seen_at_utc
        """,
        (
            normalized["item_hash"],
            normalized["source_id"],
            normalized["source_name"],
            normalized["title"],
            normalized["url"],
            normalized["canonical_url"],
            normalized["published_at_utc"],
            normalized["published_at_confidence"],
            normalized["published_at_source"],
            normalized["summary"],
            normalized["heat"],
            normalized["raw_meta_json"],
            now_iso,
            now_iso,
        ),
    )


def is_within_window(published_dt: Optional[dt.datetime], now_utc: dt.datetime, window_hours: int) -> bool:
    if published_dt is None:
        return False
    lower = now_utc - dt.timedelta(hours=window_hours)
    return lower <= published_dt <= now_utc


def classify_content_type(text: str) -> str:
    lower = text.lower()
    if any(k in lower for k in ["arxiv", "paper", "论文", "research", "benchmark", "method"]):
        return "paper"
    if any(k in lower for k in ["release", "launch", "推出", "发布", "api", "product", "tool", "agent"]):
        return "product"
    if any(k in lower for k in ["观点", "认知", "思考", "analysis", "why", "interpretability", "alignment"]):
        return "opinion"
    return "news"


def build_why_important(
    source_name: str,
    content_type: str,
    age_hours: float,
    heat_score: float,
) -> str:
    type_map = {
        "paper": "研究/论文",
        "product": "产品/工具",
        "opinion": "观点/认知",
        "news": "资讯/发布",
    }
    base = f"来源 {source_name} 影响力较高，且属于{type_map.get(content_type, '高价值内容')}。"
    if age_hours <= 6:
        base += "发布时间非常新，属于近6小时动态。"
    elif age_hours <= 24:
        base += "发布时间在24小时窗口内。"
    if heat_score > 0:
        base += "同时存在一定热度信号。"
    return base


def build_why_relevant(tool_hits: List[str], cognition_hits: List[str]) -> str:
    reasons = []
    if tool_hits:
        reasons.append("包含可立即上手的工具/工作流信息")
    if cognition_hits:
        reasons.append("包含认知升级或观点增量")
    if not reasons:
        reasons.append("与LLM/AI产品核心主题相关")
    return "；".join(reasons) + "。"


def score_candidate(
    item: Dict[str, Any],
    scoring: Dict[str, Any],
    now_utc: dt.datetime,
    window_hours: int,
) -> Optional[Dict[str, Any]]:
    title = item["title"]
    summary = item.get("summary", "")
    text = f"{title}\n{summary}"

    topic_keywords = scoring.get("topic_keywords", [])
    topic_hits = keyword_hits(text, topic_keywords)
    min_topic_hits = int(scoring.get("thresholds", {}).get("min_topic_hits", 1))
    if len(topic_hits) < min_topic_hits:
        return None

    published_dt = item.get("published_at_dt")
    if published_dt is None:
        return None

    age_hours = max(0.0, (now_utc - published_dt).total_seconds() / 3600.0)

    impact_weights = scoring.get("impact_weights", {})
    relevance_weights = scoring.get("relevance_weights", {})
    content_type_scores = scoring.get("content_type_scores", {})
    source_weights = scoring.get("source_weights", {})
    final_weights = scoring.get("final_weights", {"impact": 0.6, "relevance": 0.4})

    source_weight_raw = float(source_weights.get(item["source_id"], 50.0))
    source_component = (source_weight_raw / 100.0) * float(impact_weights.get("source", 45.0))

    recency_cap = float(impact_weights.get("recency", 20.0))
    recency_component = max(0.0, (1.0 - age_hours / float(window_hours))) * recency_cap

    content_type = classify_content_type(text)
    content_component = float(content_type_scores.get(content_type, 15.0))

    heat_value = parse_heat_score(item.get("heat", ""))
    heat_cap = float(impact_weights.get("heat", 10.0))
    heat_component = min(heat_cap, (heat_value / 100.0) * heat_cap)

    impact_score = max(0.0, min(100.0, source_component + recency_component + content_component + heat_component))

    relevance_cfg = scoring.get("relevance_keywords", {})
    tool_hits = keyword_hits(text, relevance_cfg.get("tool", []))
    cognition_hits = keyword_hits(text, relevance_cfg.get("cognition", []))

    tool_score = min(100.0, len(tool_hits) * 20.0)
    cognition_score = min(100.0, len(cognition_hits) * 20.0)

    tool_w = float(relevance_weights.get("tool", 55.0)) / 100.0
    cog_w = float(relevance_weights.get("cognition", 45.0)) / 100.0
    relevance_score = tool_w * tool_score + cog_w * cognition_score
    if relevance_score <= 0:
        relevance_score = min(45.0, 20.0 + len(topic_hits) * 5.0)

    final_score = (
        float(final_weights.get("impact", 0.6)) * impact_score
        + float(final_weights.get("relevance", 0.4)) * relevance_score
    )

    why_important = build_why_important(item["source_name"], content_type, age_hours, heat_value)
    why_relevant = build_why_relevant(tool_hits, cognition_hits)

    action_map = scoring.get("action_suggestions", {})
    action = action_map.get(content_type, "记录关键信息并安排后续跟进。")

    scored = dict(item)
    scored.update(
        {
            "content_type": content_type,
            "topic_hits": topic_hits,
            "tool_hits": tool_hits,
            "cognition_hits": cognition_hits,
            "impact_score": round(impact_score, 2),
            "relevance_score": round(relevance_score, 2),
            "final_score": round(final_score, 2),
            "why_important": why_important,
            "why_relevant": why_relevant,
            "action": action,
            "age_hours": round(age_hours, 2),
        }
    )
    return scored


def render_report(
    now_utc: dt.datetime,
    window_hours: int,
    source_total: int,
    fetched_total: int,
    in_window_total: int,
    selected: List[Dict[str, Any]],
    candidates_not_selected: List[Dict[str, Any]],
    unranked: List[Dict[str, Any]],
    source_health: List[Dict[str, Any]],
    drop_reasons: Dict[str, int],
) -> str:
    local_now = now_utc.astimezone(SHANGHAI_TZ)
    lines: List[str] = []
    lines.append(f"# AI日报｜{local_now.strftime('%Y-%m-%d')}")
    lines.append("")
    lines.append(f"- 生成时间：{local_now.strftime('%Y-%m-%d %H:%M')} (Asia/Shanghai)")
    lines.append(f"- 时间窗口：最近 {window_hours} 小时")
    lines.append(f"- 抓取信源：{source_total} 个")
    lines.append(f"- 抓取命中：{fetched_total} 条")
    lines.append(f"- 24小时内候选：{in_window_total} 条")
    lines.append(f"- 入选Top：{len(selected)} 条")
    lines.append(f"- 失败源：{sum(1 for x in source_health if x['status'] == 'error')} 个")
    lines.append("")

    lines.append("## 今日Top精选")
    lines.append("")
    if not selected:
        lines.append("最近24小时内没有符合条件的新内容，已完成抓取与健康检查。")
        lines.append("")
    else:
        for idx, item in enumerate(selected, 1):
            cn_time = to_cn_time_string(item["published_at_dt"])
            lines.append(f"### {idx}. [{item['title']}]({item['url']})")
            lines.append(f"- 来源：{item['source_name']} | 发布时间：{cn_time}")
            if item.get("published_at_confidence") == "approx_header":
                lines.append("- 时间说明：该时间来自站点 HTTP Last-Modified（近似）")
            lines.append(
                f"- 评分：综合 {item['final_score']} / 影响力 {item['impact_score']} / 相关性 {item['relevance_score']}"
            )
            if item.get("summary"):
                lines.append(f"- 摘要：{item['summary']}")
            lines.append(f"- 为什么重要：{item['why_important']}")
            lines.append(f"- 为什么和你相关：{item['why_relevant']}")
            lines.append(f"- 行动建议：{item['action']}")
            lines.append("")

    lines.append("## 本次过滤原因统计")
    lines.append("")
    lines.append(f"- 已发送去重过滤（already_reported）：{drop_reasons.get('already_reported', 0)}")
    lines.append(f"- 主题不匹配过滤（topic_miss）：{drop_reasons.get('topic_miss', 0)}")
    lines.append(f"- 缺发布时间过滤（missing_published_at）：{drop_reasons.get('missing_published_at', 0)}")
    lines.append(f"- 超出窗口过滤（out_of_window）：{drop_reasons.get('out_of_window', 0)}")
    if in_window_total > 0 and not selected:
        lines.append("- 说明：本轮存在24小时内候选，但经“去重+主题筛选”后无可入选Top条目。")
    lines.append("")

    lines.append("## 候选但未入选（24小时内）")
    lines.append("")
    if not candidates_not_selected:
        lines.append("无")
        lines.append("")
    else:
        for item in candidates_not_selected[:20]:
            cn_time = to_cn_time_string(item["published_at_dt"])
            lines.append(
                f"- [{item['title']}]({item['url']}) | {item['source_name']} | {cn_time} | 综合分 {item['final_score']}"
            )
        lines.append("")

    lines.append("## 抓取但未纳入排序（缺发布时间）")
    lines.append("")
    if not unranked:
        lines.append("无")
        lines.append("")
    else:
        for item in unranked[:20]:
            lines.append(f"- [{item['title']}]({item['url']}) | {item['source_name']}")
        lines.append("")

    lines.append("## 源健康状态")
    lines.append("")
    lines.append("| 来源 | 状态 | 抓取数 | 24h命中 | 入选数 | 备注 |")
    lines.append("|---|---|---:|---:|---:|---|")
    for health in source_health:
        note = health.get("error") or health.get("note") or ""
        note = note.replace("|", " ")[:120]
        lines.append(
            f"| {health['source_name']} | {health['status']} | {health['fetched_count']} | {health['in_window_count']} | {health['ranked_count']} | {note} |"
        )
    lines.append("")

    return "\n".join(lines).strip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="AI日报抓取与汇总")
    parser.add_argument("--config", required=True, help="sources 配置文件路径")
    parser.add_argument("--scoring-config", required=True, help="scoring 配置文件路径")
    parser.add_argument("--db", required=True, help="SQLite 数据库路径")
    parser.add_argument("--window-hours", type=int, default=24, help="时间窗口（小时）")
    parser.add_argument("--top-k", type=int, default=10, help="Top条数")
    parser.add_argument("--out", required=True, help="输出目录或输出文件路径")
    parser.add_argument("--run-log-dir", default="/Users/crane/.openclaw/workspace/state/ai-daily-runs", help="运行日志目录")
    parser.add_argument("--now", default="", help="测试用当前时间（ISO）")
    parser.add_argument("--mode", choices=["manual", "scheduled"], default="manual", help="运行模式")
    parser.add_argument("--mark-reported", type=str2bool, default=False, help="是否写入已发送去重标记")
    args = parser.parse_args()

    now_utc = parse_now_override(args.now) if args.now else utc_now()
    run_id = f"ai-daily-{now_utc.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"

    sources_cfg = load_structured_config(Path(args.config))
    scoring_cfg = load_structured_config(Path(args.scoring_config))

    sources: List[Dict[str, Any]] = [x for x in sources_cfg.get("sources", []) if x.get("enabled", True)]
    if not sources:
        raise RuntimeError("sources 为空，无法执行抓取")

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    ensure_db_schema(conn)

    conn.execute(
        "INSERT INTO runs (run_id, started_at_utc, status, window_hours, fetched_total, in_window_total, selected_total) VALUES (?, ?, 'running', ?, 0, 0, 0)",
        (run_id, to_utc_iso(now_utc), int(args.window_hours)),
    )
    conn.commit()

    normalized_items: List[Dict[str, Any]] = []
    source_health: List[Dict[str, Any]] = []
    drop_reasons: Dict[str, int] = {
        "already_reported": 0,
        "topic_miss": 0,
        "missing_published_at": 0,
        "out_of_window": 0,
    }
    mark_reported = effective_mark_reported(args.mode, bool(args.mark_reported))

    try:
        for source in sources:
            adapter_name = source.get("adapter", "html")
            adapter = get_adapter(adapter_name)
            result = adapter(source, now_utc=now_utc)

            stats = {
                "source_id": source["id"],
                "source_name": source["name"],
                "status": result.status,
                "fetched_count": 0,
                "in_window_count": 0,
                "ranked_count": 0,
                "error": result.error,
                "note": result.note,
            }

            for raw in result.items:
                normalized = normalize_item(raw, source=source, now_utc=now_utc)
                if normalized is None:
                    continue

                state = get_existing_item_state(conn, normalized["item_hash"])
                normalized["already_reported"] = bool(state.get("last_reported_run_id"))
                normalized["source_priority"] = int(source.get("priority", 50))
                normalized_items.append(normalized)
                upsert_item(conn, normalized, now_utc=now_utc)
                stats["fetched_count"] += 1

            source_health.append(stats)
            conn.commit()

        # 去重：同一 canonical_url 仅保留信息更完整的一条
        dedup_map: Dict[str, Dict[str, Any]] = {}
        for item in normalized_items:
            key = item["item_hash"]
            prev = dedup_map.get(key)
            if prev is None:
                dedup_map[key] = item
                continue

            prev_score = (1 if prev.get("published_at_dt") else 0, len(prev.get("summary", "")))
            new_score = (1 if item.get("published_at_dt") else 0, len(item.get("summary", "")))
            if new_score > prev_score:
                dedup_map[key] = item

        dedup_items = list(dedup_map.values())

        ranked_candidates: List[Dict[str, Any]] = []
        unranked_candidates: List[Dict[str, Any]] = []

        source_health_index = {x["source_id"]: x for x in source_health}

        for item in dedup_items:
            if item.get("already_reported"):
                drop_reasons["already_reported"] += 1
                continue

            source_stat = source_health_index.get(item["source_id"])

            published_dt = item.get("published_at_dt")
            if published_dt is None:
                unranked_candidates.append(item)
                drop_reasons["missing_published_at"] += 1
                continue

            if not is_within_window(published_dt, now_utc=now_utc, window_hours=int(args.window_hours)):
                drop_reasons["out_of_window"] += 1
                continue

            if source_stat is not None:
                source_stat["in_window_count"] += 1

            scored = score_candidate(
                item,
                scoring=scoring_cfg,
                now_utc=now_utc,
                window_hours=int(args.window_hours),
            )
            if scored is None:
                drop_reasons["topic_miss"] += 1
                continue

            ranked_candidates.append(scored)
            if source_stat is not None:
                source_stat["ranked_count"] += 1

        ranked_candidates.sort(
            key=lambda x: (
                x["final_score"],
                x["impact_score"],
                x["relevance_score"],
                x["published_at_dt"],
            ),
            reverse=True,
        )

        top_k = max(1, int(args.top_k))
        selected = ranked_candidates[:top_k]
        candidates_not_selected = ranked_candidates[top_k:]

        if selected and mark_reported:
            conn.executemany(
                "UPDATE items SET last_reported_run_id = ? WHERE item_hash = ?",
                [(run_id, x["item_hash"]) for x in selected],
            )
            conn.commit()

        report_markdown = render_report(
            now_utc=now_utc,
            window_hours=int(args.window_hours),
            source_total=len(sources),
            fetched_total=sum(x["fetched_count"] for x in source_health),
            in_window_total=sum(x["in_window_count"] for x in source_health),
            selected=selected,
            candidates_not_selected=candidates_not_selected,
            unranked=unranked_candidates,
            source_health=source_health,
            drop_reasons=drop_reasons,
        )

        out_path = Path(args.out)
        report_date = now_utc.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
        if out_path.suffix.lower() == ".md":
            report_path = out_path
        else:
            out_path.mkdir(parents=True, exist_ok=True)
            report_path = out_path / f"ai-daily-{report_date}.md"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report_markdown, encoding="utf-8")

        run_log_dir = Path(args.run_log_dir)
        run_log_dir.mkdir(parents=True, exist_ok=True)
        run_log_path = run_log_dir / f"run-{run_id}.json"
        run_log = {
            "run_id": run_id,
            "generated_at_utc": to_utc_iso(now_utc),
            "window_hours": int(args.window_hours),
            "source_total": len(sources),
            "fetched_total": sum(x["fetched_count"] for x in source_health),
            "in_window_total": sum(x["in_window_count"] for x in source_health),
            "selected_total": len(selected),
            "mode": args.mode,
            "mark_reported": mark_reported,
            "drop_reasons": drop_reasons,
            "selected_items": [
                {
                    "source_id": x["source_id"],
                    "title": x["title"],
                    "url": x["url"],
                    "published_at_utc": x["published_at_utc"],
                    "published_at_confidence": x.get("published_at_confidence", "exact"),
                    "published_at_source": x.get("published_at_source", "time_tag"),
                    "impact_score": x["impact_score"],
                    "relevance_score": x["relevance_score"],
                    "final_score": x["final_score"],
                }
                for x in selected
            ],
            "source_health": source_health,
            "report_path": str(report_path),
        }
        run_log_path.write_text(json.dumps(run_log, ensure_ascii=False, indent=2), encoding="utf-8")

        note = ""
        if not selected:
            if sum(x["in_window_count"] for x in source_health) > 0:
                note = "最近24小时无新增 AI 命中（已有发送或主题过滤）。"
            else:
                note = "最近24小时无新增 AI 命中，已完成抓取与健康检查。"

        conn.execute(
            "UPDATE runs SET finished_at_utc = ?, status = 'ok', fetched_total = ?, in_window_total = ?, selected_total = ?, report_path = ?, note = ? WHERE run_id = ?",
            (
                to_utc_iso(utc_now()),
                int(sum(x["fetched_count"] for x in source_health)),
                int(sum(x["in_window_count"] for x in source_health)),
                int(len(selected)),
                str(report_path),
                note,
                run_id,
            ),
        )

        conn.executemany(
            """
            INSERT INTO source_health (
                run_id,
                source_id,
                source_name,
                status,
                fetched_count,
                in_window_count,
                ranked_count,
                error,
                note,
                recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    run_id,
                    x["source_id"],
                    x["source_name"],
                    x["status"],
                    int(x["fetched_count"]),
                    int(x["in_window_count"]),
                    int(x["ranked_count"]),
                    x.get("error", ""),
                    x.get("note", ""),
                    to_utc_iso(now_utc),
                )
                for x in source_health
            ],
        )
        conn.commit()

        print(f"AI_DAILY_RUN_ID={run_id}")
        print(f"AI_DAILY_REPORT_PATH={report_path}")
        print(f"AI_DAILY_RUN_LOG={run_log_path}")
        print(f"AI_DAILY_FETCHED_TOTAL={sum(x['fetched_count'] for x in source_health)}")
        print(f"AI_DAILY_IN_WINDOW_TOTAL={sum(x['in_window_count'] for x in source_health)}")
        print(f"AI_DAILY_SELECTED_TOTAL={len(selected)}")
        if not selected:
            print("AI_DAILY_NOTE=最近24小时无新增命中，已生成无更新提醒。")
        return 0

    except Exception as exc:
        conn.execute(
            "UPDATE runs SET finished_at_utc = ?, status = 'error', note = ? WHERE run_id = ?",
            (to_utc_iso(utc_now()), str(exc), run_id),
        )
        conn.commit()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
