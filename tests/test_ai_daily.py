from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import run_ai_daily  # noqa: E402
from adapters.common import SHANGHAI_TZ, canonicalize_url, parse_datetime  # noqa: E402
from adapters.browser_html_adapter import _extract_payload, _extract_recent_7d_log_items  # noqa: E402
from adapters.feed_adapter import parse_feed_text  # noqa: E402
from adapters.html_adapter import _extract_candidate_links, _extract_detail_date_and_summary  # noqa: E402
from adapters.sitemap_html_adapter import _fetch_sitemap_entries  # noqa: E402


class AIDailyCoreTests(unittest.TestCase):
    def test_canonicalize_url_remove_tracking(self) -> None:
        raw = "https://example.com/post/abc/?utm_source=x&ref=y&id=1#section"
        normalized = canonicalize_url(raw, source_homepage="https://example.com")
        self.assertEqual(normalized, "https://example.com/post/abc?id=1")

    def test_parse_datetime_relative(self) -> None:
        now = dt.datetime(2026, 2, 8, 1, 0, 0, tzinfo=dt.timezone.utc)
        parsed = parse_datetime("2 hours ago", now_utc=now)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed, now - dt.timedelta(hours=2))

    def test_is_within_window_boundary(self) -> None:
        now = dt.datetime(2026, 2, 8, 9, 0, 0, tzinfo=dt.timezone.utc)
        inside = now - dt.timedelta(hours=24)
        outside = now - dt.timedelta(hours=24, seconds=1)
        self.assertTrue(run_ai_daily.is_within_window(inside, now, 24))
        self.assertFalse(run_ai_daily.is_within_window(outside, now, 24))

    def test_feed_parser_fixture(self) -> None:
        xml_path = Path(__file__).resolve().parent / "fixtures" / "sample_feed.xml"
        xml = xml_path.read_text(encoding="utf-8")
        source = {
            "id": "demo",
            "name": "Demo",
            "homepage": "https://example.com",
            "feed_url": "https://example.com/feed.xml",
        }
        items = parse_feed_text(xml, source)
        self.assertEqual(len(items), 2)
        self.assertIn("OpenAI", items[0].title)

    def test_html_candidate_extraction_fixture(self) -> None:
        html_path = Path(__file__).resolve().parent / "fixtures" / "sample_homepage.html"
        html = html_path.read_text(encoding="utf-8")
        source = {
            "id": "demo-html",
            "name": "DemoHtml",
            "homepage": "https://example.com",
            "max_links": 20,
            "allow_external": True,
        }
        links = _extract_candidate_links(source, html)
        self.assertGreaterEqual(len(links), 2)
        self.assertIn("SOTA 发布", links[0][0])

    def test_upsert_dedupe(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            conn = sqlite3.connect(tmp.name)
            run_ai_daily.ensure_db_schema(conn)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
            self.assertIn("published_at_confidence", cols)
            self.assertIn("published_at_source", cols)
            now = dt.datetime(2026, 2, 8, 1, 0, 0, tzinfo=dt.timezone.utc)
            item = {
                "item_hash": "hash1",
                "source_id": "s1",
                "source_name": "Source 1",
                "title": "Title",
                "url": "https://example.com/a",
                "canonical_url": "https://example.com/a",
                "published_at_utc": now.isoformat(),
                "published_at_confidence": "exact",
                "published_at_source": "time_tag",
                "summary": "summary",
                "heat": "",
                "raw_meta_json": "{}",
            }
            run_ai_daily.upsert_item(conn, item, now)
            run_ai_daily.upsert_item(conn, item, now)
            row = conn.execute("SELECT COUNT(*) FROM items WHERE item_hash='hash1'").fetchone()
            self.assertEqual(row[0], 1)
            conn.close()

    def test_score_candidate_prefers_tool_and_cognition(self) -> None:
        now = dt.datetime(2026, 2, 8, 9, 0, 0, tzinfo=dt.timezone.utc)
        item = {
            "source_id": "openai",
            "source_name": "OpenAI",
            "title": "New agent workflow for GPT API",
            "summary": "详细教程与认知分析，如何落地agent自动化。",
            "heat": "120 points",
            "published_at_dt": now - dt.timedelta(hours=2),
        }
        scoring = {
            "topic_keywords": ["ai", "gpt", "agent", "认知"],
            "thresholds": {"min_topic_hits": 1},
            "impact_weights": {"source": 45, "recency": 20, "content_type": 25, "heat": 10},
            "relevance_weights": {"tool": 55, "cognition": 45},
            "final_weights": {"impact": 0.6, "relevance": 0.4},
            "content_type_scores": {"paper": 25, "product": 23, "opinion": 21, "news": 18},
            "source_weights": {"openai": 100},
            "relevance_keywords": {
                "tool": ["workflow", "agent", "api", "教程"],
                "cognition": ["认知", "analysis"],
            },
            "action_suggestions": {
                "product": "先试用"
            },
        }
        scored = run_ai_daily.score_candidate(item, scoring, now, 24)
        self.assertIsNotNone(scored)
        self.assertGreater(scored["final_score"], 60)

    def test_browser_payload_parser_handles_quoted_json(self) -> None:
        payload = _extract_payload("\"{\\\"title\\\":\\\"x\\\",\\\"links\\\":[]}\"")
        self.assertEqual(payload.get("title"), "x")

    def test_effective_mark_reported(self) -> None:
        self.assertTrue(run_ai_daily.effective_mark_reported("scheduled", False))
        self.assertTrue(run_ai_daily.effective_mark_reported("scheduled", True))
        self.assertFalse(run_ai_daily.effective_mark_reported("manual", False))
        self.assertTrue(run_ai_daily.effective_mark_reported("manual", True))

    def test_dario_last_modified_fallback(self) -> None:
        class FakeResp:
            def __init__(self):
                self.status_code = 200
                self.text = "<html><body><p>hello</p></body></html>"
                self.headers = {"Last-Modified": "Sat, 07 Feb 2026 12:23:52 GMT"}

        with mock.patch("adapters.html_adapter.requests.get", return_value=FakeResp()):
            date_value, summary, source, confidence = _extract_detail_date_and_summary(
                "https://example.com/a",
                allow_header_last_modified_fallback=True,
            )
        self.assertTrue(date_value.startswith("2026-02-07"))
        self.assertEqual(source, "http_last_modified")
        self.assertEqual(confidence, "approx_header")
        self.assertEqual(summary, "hello")

    def test_waytoagi_recent_7d_log_extraction(self) -> None:
        payload = {
            "body_text": "通往AGI之路\n🎏 近 7 日更新日志\n2 月 7 日\n2 月 6 日\n2 月 5 日\n",
            "links": [
                {"href": "https://waytoagi.feishu.cn/wiki/x", "text": "🎏 近 7 日更新日志", "context": "近 7 日更新日志 2 月 7 日"},
                {"href": "https://waytoagi.feishu.cn/wiki/y", "text": "2 月 6 日更新", "context": "2 月 6 日"},
            ],
        }
        source = {
            "id": "waytoagi_feishu_wiki",
            "name": "WaytoAGI Feishu Wiki",
            "homepage": "https://waytoagi.feishu.cn/wiki/QPe5w5g7UisbEkkow8XcDmOpn8e",
            "mode": "recent_7d_log",
        }
        now = dt.datetime(2026, 2, 8, 4, 0, 0, tzinfo=dt.timezone.utc)
        items = _extract_recent_7d_log_items(payload=payload, source=source, now_utc=now)
        self.assertGreaterEqual(len(items), 2)
        self.assertIn("更新日志", items[0].title)
        self.assertIn("published_at_source", items[0].raw_meta)
        parsed = parse_datetime(items[0].published_at)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.astimezone(SHANGHAI_TZ).hour, 0)

    def test_sitemap_parser_fixture(self) -> None:
        fixtures = Path(__file__).resolve().parent / "fixtures"
        xml_index = (fixtures / "sample_sitemap_index.xml").read_text(encoding="utf-8")
        xml_urlset = (fixtures / "sample_sitemap_urlset.xml").read_text(encoding="utf-8")

        class FakeResp:
            def __init__(self, text):
                self.status_code = 200
                self.text = text

        def fake_get(url, headers=None, timeout=0):
            if url.endswith("sitemap-posts.xml"):
                return FakeResp(xml_urlset)
            return FakeResp(xml_index)

        with mock.patch("adapters.sitemap_html_adapter.requests.get", side_effect=fake_get):
            entries = _fetch_sitemap_entries(
                sitemap_url="https://example.com/sitemap.xml",
                headers={"User-Agent": "test"},
                max_depth=2,
                max_urls=20,
            )

        self.assertEqual(len(entries), 2)
        self.assertIn("https://example.com/posts/2026/02/08/a", entries[0][0])


if __name__ == "__main__":
    unittest.main()
