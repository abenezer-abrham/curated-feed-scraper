"""Unit tests for video filtering, feed parsing, curation fallback, and export."""

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.request

from main import deduplicate_articles, select_diverse_top
from scraper.fetchers import parse_html_blog, parse_rss_or_atom
from scraper.filters import is_video_content, score_article
from scraper.gemini_curator import GeminiCurator
from scraper.models import Article, Source
from scraper.pipeline import ScrapeResult, load_config
from scraper.storage import FeedStorage, export_html, export_json, export_markdown
from server import FeedServerState, make_handler, render_dashboard_html


class TestVideoFilter(unittest.TestCase):
    def test_rejects_video_domains_and_paths(self):
        self.assertTrue(is_video_content("https://www.youtube.com/watch?v=abc123", "Breaking news"))
        self.assertTrue(is_video_content("https://youtu.be/xyz", "Explainer"))
        self.assertTrue(is_video_content("https://www.tiktok.com/@user/video/123", "Clip"))
        self.assertTrue(is_video_content("https://vimeo.com/99999", "Documentary"))
        self.assertTrue(is_video_content("https://example.com/news/clip.mp4", "Report"))
        self.assertTrue(is_video_content("https://example.com/article", "[Video] Server outage"))
        self.assertTrue(is_video_content("https://example.com/film", "Watch the Official Trailer for Dune 3"))
        self.assertTrue(is_video_content("https://news.google.com/rss/articles/xyz", "Breaking update - Facebook"))

    def test_rejects_video_only_iframe_embed(self):
        html = '<iframe src="https://www.youtube.com/embed/abc"></iframe><p>Watch above.</p>'
        self.assertTrue(is_video_content("https://example.com/post-1", "Daily briefing", html))

    def test_keeps_real_text_articles(self):
        html = "<p>" + ("Detailed forensic investigation of a government portal outage. " * 6) + "</p>"
        self.assertFalse(
            is_video_content(
                "https://krebsonsecurity.com/2026/12/critical-infrastructure-incident/",
                "Forensic analysis of government network shutdown",
                html,
            )
        )


class TestParsersAndScoring(unittest.TestCase):
    def test_parse_rss_filters_videos_and_keeps_articles(self):
        rss = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <title>Test Feed</title>
            <item>
              <title>Government portal shut down after ransomware breach</title>
              <link>https://example.com/blog/ransomware-shutdown</link>
              <pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate>
              <description>&lt;p&gt;Investigators confirmed unauthorized access forced an indefinite shutdown.&lt;/p&gt;</description>
            </item>
            <item>
              <title>[Video] Watch live recap</title>
              <link>https://www.youtube.com/watch?v=dQw4w9WgXcQ</link>
              <description>YouTube recap</description>
            </item>
          </channel>
        </rss>"""
        src = Source(name="Test RSS", url="https://example.com/rss", source_type="rss", category="cybersecurity")
        articles = parse_rss_or_atom(rss, src)
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].title, "Government portal shut down after ransomware breach")
        self.assertIn("indefinite shutdown", articles[0].summary)

    def test_parse_atom_feed(self):
        atom = """<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Security Blog</title>
          <entry>
            <title>Deep dive into zero-day exploitation</title>
            <link rel="alternate" href="https://example.org/zero-day-post"/>
            <updated>2026-12-07T08:30:00Z</updated>
            <summary>Technical breakdown of the vulnerability chain and mitigation steps.</summary>
          </entry>
        </feed>"""
        src = Source(name="Atom Blog", url="https://example.org/atom.xml", source_type="atom", category="cybersecurity")
        articles = parse_rss_or_atom(atom, src)
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://example.org/zero-day-post")

    def test_parse_html_blog(self):
        html_doc = """
        <html><body><main>
          <article>
            <h2><a href="/posts/ethiopia-insa-report">INSA warns on rising critical infrastructure scans</a></h2>
            <p>A detailed look at network telemetry and defensive measures.</p>
          </article>
          <article>
            <h2><a href="https://youtube.com/watch?v=12345">Video discussion on cyber threats</a></h2>
          </article>
        </main></body></html>
        """
        src = Source(name="Local Blog", url="https://blog.example.com/", source_type="html", category="ethiopia_news")
        articles = parse_html_blog(html_doc, src)
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].url, "https://blog.example.com/posts/ethiopia-insa-report")

    def test_scoring_and_deduplication(self):
        a1 = Article(
            title="Critical agency shut down after cyberattack",
            url="https://example.com/a1/",
            source_name="Test",
            category="cybersecurity",
            summary="Full forensic post describing how systems were hacked and taken offline indefinitely.",
        )
        a2 = Article(
            title="Critical agency shut down after cyberattack",
            url="https://example.com/a1#top",
            source_name="Mirror",
            category="cybersecurity",
        )
        a3 = Article(
            title="Critical agency shut down after cyberattack - Other Outlet",
            url="https://other.com/story",
            source_name="Other",
            category="cybersecurity",
        )
        deduped = deduplicate_articles([a1, a2, a3])
        self.assertEqual(len(deduped), 1)
        diverse = select_diverse_top([a1, a2, a3], limit=2, max_per_source=1)
        self.assertEqual(len(diverse), 2)
        score, tags = score_article(a1, ["cyberattack", "hacked", "shut down"], topic_query="cyberattack")
        self.assertGreater(score, 8.0)
        self.assertIn("cyberattack", tags)


class TestGeminiAndStorage(unittest.TestCase):
    def test_gemini_fallback_without_key(self):
        curator = GeminiCurator(api_key="")
        self.assertFalse(curator.available)
        items = [Article(title="Post 1", url="https://example.com/1", source_name="S", category="tech_blogs")]
        curated, used = curator.curate_articles(items, interests=["tech"], limit=5)
        self.assertFalse(used)
        self.assertEqual(len(curated), 1)

    @patch("scraper.gemini_curator.requests.post")
    def test_gemini_curation_parses_response(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.raise_for_status.return_value = None
        mock_post.return_value.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"selected": [{"id": 0, "score": 9.5, "reason": "Verified infrastructure outage analysis.", "summary": "Agency taken offline.", "tags": ["cyberattack", "outage"]}]}'
                            }
                        ]
                    }
                }
            ]
        }
        curator = GeminiCurator(api_key="fake-test-key")
        items = [Article(title="Agency offline", url="https://example.com/1", source_name="Blog", category="cybersecurity")]
        curated, used = curator.curate_articles(items, interests=["cyberattack"], limit=5)
        self.assertTrue(used)
        self.assertEqual(curated[0].score, 9.5)
        self.assertEqual(curated[0].curated_reason, "Verified infrastructure outage analysis.")

    def test_storage_dedup_and_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = FeedStorage(tmp_path / "feed.db")
            art = Article(
                title="Investigative Blog Post",
                url="https://example.com/post",
                source_name="Bellingcat",
                category="investigative",
                summary="Deep OSINT findings.",
                score=7.5,
                tags=["osint"],
            )
            self.assertEqual(len(storage.filter_unseen([art])), 1)
            storage.mark_seen([art])
            self.assertEqual(len(storage.filter_unseen([art])), 0)

            export_markdown([art], tmp_path / "feed.md", topic="osint", gemini_used=False)
            export_json([art], tmp_path / "feed.json")
            export_html([art], tmp_path / "feed.html", topic="osint", gemini_used=False)

            self.assertIn("Investigative Blog Post", (tmp_path / "feed.md").read_text(encoding="utf-8"))
            self.assertIn("Investigative Blog Post", (tmp_path / "feed.json").read_text(encoding="utf-8"))
            self.assertIn("Investigative Blog Post", (tmp_path / "feed.html").read_text(encoding="utf-8"))

            # Test persistent 24/7 archive upsert & query
            inserted = storage.upsert_articles([art])
            self.assertEqual(inserted, 1)
            self.assertEqual(storage.upsert_articles([art]), 0)
            storage.record_run(total_collected=1, new_added=1, gemini_used=False, errors=[])

            queried = storage.query_feed(category="investigative", query="OSINT", limit=10)
            self.assertEqual(len(queried), 1)
            self.assertEqual(queried[0]["title"], "Investigative Blog Post")
            status = storage.get_status()
            self.assertEqual(status["total_archived"], 1)
            self.assertEqual(status["last_run"]["new_added"], 1)


class TestLiveServer(unittest.TestCase):
    def test_wsj_dashboard_and_api_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "sources.json"
            cfg.write_text('{"default_interests": ["cyber"], "sources": []}', encoding="utf-8")

            sample_article = Article(
                title="National Infrastructure Portal Restored After Breach",
                url="https://example.com/restored",
                source_name="BleepingComputer",
                category="cybersecurity",
                published_at="2026-12-08 00:10",
                summary="Systems were taken offline to contain unauthorized access.",
                score=12.0,
                tags=["breach", "infrastructure"],
            )

            def fake_scrape(**kwargs):
                st = FeedStorage(kwargs["db_path"])
                added = st.upsert_articles([sample_article])
                st.record_run(total_collected=1, new_added=added, gemini_used=False, errors=[])
                return ScrapeResult(
                    curated_articles=[sample_article],
                    total_collected=1,
                    new_added=added,
                    gemini_used=False,
                    errors=[],
                )

            state = FeedServerState(
                config_path=cfg,
                db_path=tmp_path / "feed.db",
                output_dir=tmp_path / "out",
                interval_seconds=900,
                scrape_fn=fake_scrape,
            )
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()

            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                    html_body = resp.read().decode("utf-8")
                    self.assertIn("THE CURATED DISPATCH", html_body)

                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/refresh", method="POST", data=b"")
                with urllib.request.urlopen(req) as resp:
                    refresh_data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(refresh_data["ok"])
                    self.assertEqual(refresh_data["new_added"], 1)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/feed?category=cybersecurity") as resp:
                    feed_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(feed_data["count"], 1)
                    self.assertEqual(feed_data["articles"][0]["title"], sample_article.title)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as resp:
                    status_data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(status_data["total_archived"], 1)
            finally:
                state.stop()
                httpd.shutdown()
                httpd.server_close()

    def test_static_mode_and_cold_start_refresh(self):
        static_html = render_dashboard_html(static_mode=True)
        live_html = render_dashboard_html(static_mode=False)
        self.assertIn("const STATIC_MODE = true;", static_html)
        self.assertIn("const STATIC_MODE = false;", live_html)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "sources.json"
            cfg.write_text('{"default_interests": [], "sources": []}', encoding="utf-8")
            calls = []

            def fake_scrape(**kwargs):
                calls.append(True)
                st = FeedStorage(kwargs["db_path"])
                st.record_run(total_collected=0, new_added=0, gemini_used=False, errors=[])
                return ScrapeResult([], 0, 0, False, [])

            state = FeedServerState(
                config_path=cfg,
                db_path=tmp_path / "feed.db",
                output_dir=tmp_path / "out",
                interval_seconds=900,
                scrape_fn=fake_scrape,
            )
            state.ensure_fresh_if_stale()
            self.assertEqual(len(calls), 1)

    @patch("scraper.pipeline.requests.get")
    def test_load_config_from_remote_sources_url(self, mock_get):
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "default_interests": ["cyberattack"],
            "sources": [
                {"name": "Remote Blog", "url": "https://example.com/feed.xml", "source_type": "rss"}
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            local_cfg = Path(tmp) / "sources.json"
            local_cfg.write_text('{"default_interests": [], "sources": []}', encoding="utf-8")
            sources, interests = load_config(local_cfg, sources_url="https://cdn.example.com/sources.json")
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].name, "Remote Blog")
            self.assertEqual(interests, ["cyberattack"])


if __name__ == "__main__":
    unittest.main()
