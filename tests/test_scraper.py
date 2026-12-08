"""Unit tests for video filtering, feed parsing, curation fallback, and export."""

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request

from main import deduplicate_articles, select_diverse_top
from scraper.fetchers import (
    enrich_articles_with_bodies,
    extract_article_details,
    fetch_source,
    parse_html_blog,
    parse_rss_or_atom,
    parse_substack_archive,
)
from scraper.filters import derive_key_points, is_video_content, score_article
from scraper.gemini_curator import GeminiCurator
from scraper.models import Article, Source
from scraper.pipeline import ScrapeResult, load_config, run_scrape_cycle
from scraper.storage import (
    FeedStorage,
    article_slug,
    export_article_pages,
    export_html,
    export_json,
    export_markdown,
)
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

    def test_extract_article_details_structure_and_boilerplate_removal(self):
        html_doc = """
        <html>
          <head>
            <meta name="author" content="Jane Doe">
            <meta property="og:image" content="https://example.com/hero.jpg">
            <meta property="og:description" content="Detailed technical postmortem of the regional fiber outage and BGP recovery.">
          </head>
          <body>
            <article>
              <div class="newsletter-box"><p>Sign up for our newsletter to get daily updates.</p></div>
              <h2>Root Cause Analysis</h2>
              <p>Engineers traced the four-hour disruption to a misconfigured BGP route filter deployed at 04:12 UTC.</p>
              <blockquote>Redundancy failed because both upstream transit links shared the same peering router.</blockquote>
              <ul><li>Rolled back route policy within 18 minutes of detection across 12 POPs.</li></ul>
              <pre>bgp router-id 192.0.2.1</pre>
            </article>
          </body>
        </html>
        """
        details = extract_article_details(html_doc, base_url="https://example.com/post")
        self.assertEqual(details["author"], "Jane Doe")
        self.assertEqual(details["image_url"], "https://example.com/hero.jpg")
        self.assertIn("## Root Cause Analysis", details["full_text"])
        self.assertIn("> Redundancy failed", details["full_text"])
        self.assertIn("- Rolled back route policy", details["full_text"])
        self.assertIn("```", details["full_text"])
        self.assertNotIn("Sign up for our newsletter", details["full_text"])

        kps = derive_key_points("BGP Outage Report", details["full_text"], details["summary"])
        self.assertGreaterEqual(len(kps), 1)

    def test_extract_article_details_keeps_paragraphs_inside_outer_list_wrapper(self):
        html_doc = """
        <html><body><ul><li>
          <div class="entry-content">
            <p>First detailed paragraph inside an outer WordPress list wrapper that must not be dropped.</p>
            <p>Second detailed paragraph with technical findings and full context for the reader.</p>
          </div>
        </li></ul></body></html>
        """
        details = extract_article_details(html_doc, base_url="https://example.com/wp-post")
        self.assertIn("First detailed paragraph", details["full_text"])
        self.assertIn("Second detailed paragraph", details["full_text"])

    @patch("scraper.fetchers.fetch_article_details")
    def test_enrich_articles_uses_cache_and_filters_resolved_videos(self, mock_fetch):
        cached_art = Article(
            title="Cached Deep Dive",
            url="https://example.com/cached",
            source_name="Blog",
            category="cs_tech",
            summary="Short",
        )
        gn_video_art = Article(
            title="Google News Video Redirect",
            url="https://news.google.com/rss/articles/video123",
            source_name="Google News",
            category="movies",
            summary="Clip",
        )
        mock_fetch.return_value = {
            "resolved_url": "https://www.youtube.com/watch?v=abc",
            "full_text": "",
            "summary": "",
            "author": "",
            "image_url": "",
            "is_video": True,
        }
        cache = {
            "https://example.com/cached": {
                "full_text": "Detailed paragraph from SQLite cache. " * 20,
                "summary": "Cached rich summary of at least moderate length for the reader.",
                "author": "Cache Author",
                "image_url": "https://example.com/img.png",
                "key_points": ["Key finding 1"],
            }
        }
        res = enrich_articles_with_bodies([cached_art, gn_video_art], cached_by_url=cache)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].author, "Cache Author")
        self.assertEqual(res[0].key_points, ["Key finding 1"])
        mock_fetch.assert_called_once_with("https://news.google.com/rss/articles/video123")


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
                full_text="## Investigation\n\nSatellite imagery confirmed new construction at the facility.\n\n> Local records corroborated the timeline across three districts.",
                author="Research Team",
                key_points=["Satellite imagery confirmed new construction."],
                score=7.5,
                tags=["osint"],
            )
            self.assertEqual(len(storage.filter_unseen([art])), 1)
            storage.mark_seen([art])
            self.assertEqual(len(storage.filter_unseen([art])), 0)

            export_markdown([art], tmp_path / "feed.md", topic="osint", gemini_used=False)
            export_json([art], tmp_path / "feed.json")
            export_html([art], tmp_path / "feed.html", topic="osint", gemini_used=False)

            md_text = (tmp_path / "feed.md").read_text(encoding="utf-8")
            html_text = (tmp_path / "feed.html").read_text(encoding="utf-8")
            self.assertIn("Investigative Blog Post", md_text)
            self.assertIn("Satellite imagery confirmed", md_text)
            self.assertIn("Investigative Blog Post", (tmp_path / "feed.json").read_text(encoding="utf-8"))
            self.assertIn("Read Full Dispatch", html_text)
            self.assertIn("Local records corroborated", html_text)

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

                with patch("server.fetch_article_details") as mock_details:
                    mock_details.return_value = {
                        "resolved_url": sample_article.url,
                        "full_text": "## Incident Timeline\n\nSystems were isolated and rebuilt from offline backups.",
                        "summary": "Systems were isolated and rebuilt from offline backups after detection.",
                        "author": "Security Desk",
                        "image_url": "",
                        "is_video": False,
                    }
                    encoded = urllib.parse.quote(sample_article.url, safe="")
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/article?url={encoded}") as resp:
                        art_data = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(art_data["article"]["author"], "Security Desk")
                        self.assertIn("Incident Timeline", art_data["article"]["full_text"])

                    slug = article_slug(sample_article.url, sample_article.title)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/articles/{slug}.html") as resp:
                        page_html = resp.read().decode("utf-8")
                        self.assertIn(sample_article.title, page_html)
                        self.assertIn("Incident Timeline", page_html)
                        self.assertIn("../index.html", page_html)
            finally:
                state.stop()
                httpd.shutdown()
                httpd.server_close()

    def test_static_mode_and_cold_start_refresh(self):
        static_html = render_dashboard_html(static_mode=True)
        live_html = render_dashboard_html(static_mode=False)
        self.assertIn("const STATIC_MODE = true;", static_html)
        self.assertIn("const STATIC_MODE = false;", live_html)
        self.assertIn("readerModal", static_html)
        self.assertIn("viewBtn", static_html)
        self.assertIn("renderStructuredBlocks", static_html)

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


class TestDedicatedPagesAndUnlimitedPipeline(unittest.TestCase):
    def test_export_article_pages_and_storage_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = FeedStorage(tmp_path / "feed.db")
            old_gn = Article(
                title="Resolved News",
                url="https://news.google.com/rss/articles/CBMiTest",
                source_name="Google News",
                category="ethiopia_cyber",
                summary="Short snippet",
            )
            canonical = Article(
                title="Resolved News",
                url="https://publisher.example.org/resolved-news",
                source_name="Google News",
                category="ethiopia_cyber",
                summary="Full publisher summary of the cybersecurity investigation.",
                full_text="Paragraph one of detailed coverage.\n\nParagraph two with technical evidence.",
                author="Reporter",
                key_points=["Evidence confirmed."],
            )
            extra = Article(
                title="Second Dedicated Dispatch",
                url="https://publisher.example.org/second-story",
                source_name="Blog",
                category="cs_tech",
                summary="Compilers and kernel optimizations.",
                full_text="Detailed kernel notes.\n\nBenchmark tables and conclusions.",
            )
            storage.upsert_articles([old_gn])
            self.assertEqual(len(storage.get_unfetched_archived_articles()), 1)

            storage.upsert_articles([canonical, extra], mark_body_fetched=True)
            deleted = storage.cleanup_resolved_urls({old_gn.url: canonical.url})
            self.assertEqual(deleted, 1)
            self.assertEqual(storage.count_feed(), 2)
            self.assertEqual(len(storage.get_unfetched_archived_articles()), 0)

            all_items = storage.query_feed(limit=None)
            articles_dir = tmp_path / "articles"
            stale = articles_dir / "stale-old-story.html"
            articles_dir.mkdir(parents=True, exist_ok=True)
            stale.write_text("stale", encoding="utf-8")

            count = export_article_pages(all_items, articles_dir)
            self.assertEqual(count, 2)
            self.assertFalse(stale.exists())
            page_file = articles_dir / f"{all_items[0]['slug']}.html"
            self.assertTrue(page_file.exists())
            page_html = page_file.read_text(encoding="utf-8")
            self.assertIn("THE CURATED DISPATCH", page_html)
            self.assertIn("../index.html", page_html)

    def test_parse_substack_archive_and_unlimited_pipeline(self):
        src = Source(name="Substack Test", url="https://sub.example.com/api/v1/archive", source_type="json_substack", category="world_economy")
        payload = json.dumps([
            {
                "title": "Global Trade Shifts in 2026",
                "canonical_url": "https://sub.example.com/p/global-trade",
                "subtitle": "Tariffs and supply chain rerouting across continents.",
                "body_html": "<p>First detailed paragraph on global tariffs and port volume shifts.</p><p>Second paragraph on manufacturing capacity.</p>",
                "post_date": "2026-12-08T10:00:00Z",
                "publishedBylines": [{"name": "Econ Writer"}],
            }
        ])
        arts = parse_substack_archive(payload, src)
        self.assertEqual(len(arts), 1)
        self.assertEqual(arts[0].author, "Econ Writer")
        self.assertIn("port volume shifts", arts[0].full_text)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = tmp_path / "sources.json"
            cfg.write_text(json.dumps({
                "default_interests": ["tariff", "kernel"],
                "sources": [
                    {"name": "Feed A", "url": "https://a.example.com/rss", "source_type": "rss", "category": "world_economy", "max_pages": 2}
                ],
            }), encoding="utf-8")

            rss_p1 = """<?xml version="1.0"?><rss version="2.0"><channel>
              <item><title>Story One on Tariffs</title><link>https://a.example.com/1</link><description>Tariff details one.</description></item>
              <item><title>Story Two on Kernels</title><link>https://a.example.com/2</link><description>Kernel details two.</description></item>
            </channel></rss>"""
            rss_p2 = """<?xml version="1.0"?><rss version="2.0"><channel>
              <item><title>Story Three on Trade</title><link>https://a.example.com/3</link><description>Trade details three.</description></item>
            </channel></rss>"""

            class FakeResp:
                def __init__(self, text, status=200, url="https://a.example.com/rss", ctype="application/xml"):
                    self.text = text
                    self.status_code = status
                    self.url = url
                    self.headers = {"content-type": ctype}
                def raise_for_status(self):
                    if self.status_code >= 400:
                        raise RuntimeError("http error")

            def fake_get(url, **kwargs):
                if "paged=2" in url:
                    return FakeResp(rss_p2, url=url)
                if url.endswith("/rss"):
                    return FakeResp(rss_p1, url=url)
                return FakeResp(f"<article><p>{'Full dedicated article prose for ' + url + '. ' * 12}</p></article>", url=url, ctype="text/html")

            with patch("scraper.fetchers._get_session") as mock_sess:
                mock_sess.return_value.get.side_effect = fake_get
                res = run_scrape_cycle(
                    config_path=cfg,
                    db_path=tmp_path / "feed.db",
                    output_dir=tmp_path / "out",
                    limit=0,
                    fetch_bodies=True,
                )
            self.assertEqual(res.total_collected, 3)
            self.assertEqual(len(res.curated_articles), 3)
            out_articles = list((tmp_path / "out" / "articles").glob("*.html"))
            self.assertEqual(len(out_articles), 3)
            feed_json = json.loads((tmp_path / "out" / "feed.json").read_text(encoding="utf-8"))
            self.assertEqual(feed_json["count"], 3)
            self.assertTrue(all(item["page_url"].startswith("articles/") for item in feed_json["articles"]))


if __name__ == "__main__":
    unittest.main()
