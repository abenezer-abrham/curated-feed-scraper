#!/usr/bin/env python3
"""24/7 background scraper + WSJ-inspired live editorial web reader."""

import argparse
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

from scraper.pipeline import run_scrape_cycle
from scraper.storage import FeedStorage

BASE_DIR = Path(__file__).resolve().parent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("curated_server")


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en" data-theme="paper">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>The Curated Dispatch — 24/7 Live Blog &amp; News Reader</title>
  <style>
    :root {
      --bg: #faf8f4;
      --surface: #ffffff;
      --border: #d8d2c7;
      --border-strong: #1c1917;
      --text: #18181b;
      --muted: #57534e;
      --accent: #0c4a6e;
      --tag-bg: #f1ede4;
      --tag-text: #44403c;
      --live: #15803d;
    }
    html[data-theme="dark"] {
      --bg: #0e1116;
      --surface: #161b22;
      --border: #30363d;
      --border-strong: #e6edf3;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --tag-bg: #21262d;
      --tag-text: #79c0ff;
      --live: #3fb950;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      line-height: 1.5;
    }
    .page {
      max-width: 1180px;
      margin: 0 auto;
      padding: 1.25rem 1.25rem 3rem;
    }
    .masthead {
      border-top: 4px solid var(--border-strong);
      border-bottom: 1px solid var(--border-strong);
      padding: 0.9rem 0 0.85rem;
      margin-bottom: 0.75rem;
    }
    .masthead-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.75rem;
      font-size: 0.8rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
    }
    .live-dot {
      display: inline-block;
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--live);
      margin-right: 6px;
      vertical-align: middle;
    }
    .masthead h1 {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: clamp(2rem, 4vw, 3rem);
      font-weight: 700;
      letter-spacing: -0.02em;
      text-align: center;
      margin: 0.35rem 0 0.2rem;
    }
    .tagline {
      text-align: center;
      font-size: 0.85rem;
      color: var(--muted);
      letter-spacing: 0.04em;
      text-transform: uppercase;
    }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 0.75rem;
      border-bottom: 2px solid var(--border);
      padding-bottom: 0.75rem;
      margin-bottom: 1.25rem;
    }
    .tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem;
    }
    .tab {
      border: 1px solid var(--border);
      background: transparent;
      color: var(--text);
      padding: 0.4rem 0.75rem;
      font-size: 0.82rem;
      font-weight: 600;
      cursor: pointer;
      border-radius: 4px;
    }
    .tab.active {
      background: var(--border-strong);
      color: var(--bg);
      border-color: var(--border-strong);
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.5rem;
    }
    input[type="search"] {
      padding: 0.42rem 0.7rem;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      border-radius: 4px;
      min-width: 210px;
      font-size: 0.86rem;
    }
    .btn {
      border: 1px solid var(--border-strong);
      background: var(--border-strong);
      color: var(--bg);
      padding: 0.42rem 0.85rem;
      font-size: 0.82rem;
      font-weight: 600;
      border-radius: 4px;
      cursor: pointer;
    }
    .btn.secondary {
      background: transparent;
      color: var(--text);
      border-color: var(--border);
    }
    .btn:disabled { opacity: 0.55; cursor: wait; }
    .status-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 0.5rem;
      font-size: 0.8rem;
      color: var(--muted);
      margin-bottom: 1.15rem;
    }
    .lead-story {
      background: var(--surface);
      border: 1px solid var(--border);
      border-top: 3px solid var(--border-strong);
      padding: 1.35rem 1.5rem;
      margin-bottom: 1.4rem;
    }
    .lead-kicker {
      font-size: 0.74rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--accent);
      margin-bottom: 0.35rem;
    }
    .lead-story h2 {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: clamp(1.45rem, 2.5vw, 2rem);
      line-height: 1.2;
      margin: 0 0 0.6rem;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 1.1rem;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 1.05rem 1.15rem;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }
    .card h3 {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.12rem;
      line-height: 1.3;
      margin: 0.3rem 0 0.5rem;
    }
    a.headline-link {
      color: var(--text);
      text-decoration: none;
    }
    a.headline-link:hover {
      color: var(--accent);
      text-decoration: underline;
    }
    .meta {
      font-size: 0.76rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }
    .summary {
      font-size: 0.9rem;
      color: var(--muted);
      margin: 0.3rem 0 0.75rem;
    }
    .tags {
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem;
    }
    .tag {
      background: var(--tag-bg);
      color: var(--tag-text);
      font-size: 0.72rem;
      padding: 0.14rem 0.5rem;
      border-radius: 3px;
    }
    .empty {
      padding: 2rem;
      text-align: center;
      border: 1px dashed var(--border);
      color: var(--muted);
    }
  </style>
</head>
<body>
  <div class="page">
    <header class="masthead">
      <div class="masthead-top">
        <span><span class="live-dot"></span>24/7 Continuous Wire</span>
        <span id="todayLabel"></span>
        <span>Text Blogs &amp; News Only · No Videos</span>
      </div>
      <h1>THE CURATED DISPATCH</h1>
      <div class="tagline">CS &amp; Cybersecurity · World Economy · Movies · Internet Culture · World Christianity · Ethiopia</div>
    </header>

    <div class="toolbar">
      <div class="tabs" id="categoryTabs">
        <button class="tab active" data-cat="all">All Stories</button>
        <button class="tab" data-cat="cs_cyber">CS &amp; Cyber</button>
        <button class="tab" data-cat="world_economy">World Economy</button>
        <button class="tab" data-cat="movies">Movies</button>
        <button class="tab" data-cat="pop_culture">Pop Culture</button>
        <button class="tab" data-cat="christianity">Christianity</button>
        <button class="tab" data-cat="ethiopia">Ethiopia</button>
      </div>
      <div class="controls">
        <input id="searchBox" type="search" placeholder="Filter: breach, AI, film, church, tariff...">
        <button class="btn" id="refreshBtn">&#8635; Refresh Feed</button>
        <button class="btn secondary" id="themeBtn">Theme</button>
      </div>
    </div>

    <div class="status-bar">
      <span id="statusText">Loading wire status...</span>
      <span id="countdownText"></span>
    </div>

    <main id="feedContainer"></main>
  </div>

  <script>
    const STATIC_MODE = __STATIC_MODE__;
    const state = { category: 'all', q: '', nextScrapeIso: null, allStaticArticles: [] };

    const savedTheme = localStorage.getItem('dispatch_theme') || 'paper';
    document.documentElement.setAttribute('data-theme', savedTheme);
    document.getElementById('todayLabel').textContent = new Date().toLocaleDateString(undefined, {
      weekday: 'long', year: 'numeric', month: 'long', day: 'numeric'
    });

    function esc(str) {
      const div = document.createElement('div');
      div.textContent = str || '';
      return div.innerHTML;
    }

    function matchesCategory(art, cat) {
      if (cat === 'all') return true;
      if (cat === 'cs_cyber') return ['cs_tech', 'cybersecurity', 'investigative'].includes(art.category);
      if (cat === 'ethiopia') return art.category === 'ethiopia_news' || art.category === 'ethiopia_cyber';
      if (cat === 'tech') return art.category === 'cs_tech' || art.category === 'tech_blogs' || art.category === 'global_tech';
      return art.category === cat;
    }

    function filterStaticArticles(articles) {
      const q = state.q.trim().toLowerCase();
      return articles.filter(art => {
        if (!matchesCategory(art, state.category)) return false;
        if (!q) return true;
        const hay = `${art.title} ${art.summary} ${art.source_name} ${(art.tags || []).join(' ')}`.toLowerCase();
        return hay.includes(q);
      });
    }

    async function loadFeed() {
      if (STATIC_MODE) {
        const res = await fetch('./feed.json?t=' + Date.now(), { cache: 'no-store' });
        const data = await res.json();
        state.allStaticArticles = data.articles || [];
        const st = data.status || {};
        renderStatus({
          last_run: st.last_run || null,
          total_archived: st.total_archived || state.allStaticArticles.length,
          is_scraping: false,
          next_scrape_at: null
        });
        renderFeed(filterStaticArticles(state.allStaticArticles));
        return;
      }

      const params = new URLSearchParams({
        category: state.category,
        q: state.q,
        limit: '45'
      });
      const [feedRes, statusRes] = await Promise.all([
        fetch('/api/feed?' + params.toString()),
        fetch('/api/status')
      ]);
      const feedData = await feedRes.json();
      const statusData = await statusRes.json();
      renderStatus(statusData);
      renderFeed(feedData.articles || []);
    }

    function renderStatus(st) {
      state.nextScrapeIso = st.next_scrape_at;
      const last = st.last_run
        ? `Last scrape: ${new Date(st.last_run.ran_at).toLocaleTimeString()} (+${st.last_run.new_added} new, ${st.last_run.total_collected} scanned)`
        : 'Waiting for initial scrape';
      const scrapingBadge = st.is_scraping ? ' · Scraping now...' : '';
      document.getElementById('statusText').textContent =
        `${last} · Archived: ${st.total_archived} articles${scrapingBadge}`;
    }

    function updateCountdown() {
      const el = document.getElementById('countdownText');
      if (STATIC_MODE) { el.textContent = 'Cloud-hosted static wire · Auto-updated via GitHub Actions'; return; }
      if (!state.nextScrapeIso) { el.textContent = ''; return; }
      const diffSec = Math.max(0, Math.round((new Date(state.nextScrapeIso) - new Date()) / 1000));
      const m = Math.floor(diffSec / 60);
      const s = diffSec % 60;
      el.textContent = `Next auto-scrape in ${m}m ${String(s).padStart(2, '0')}s`;
    }

    function renderFeed(articles) {
      const root = document.getElementById('feedContainer');
      if (!articles.length) {
        root.innerHTML = '<div class="empty">No matching stories yet. Click <strong>Refresh Feed</strong> or clear filters.</div>';
        return;
      }

      const [lead, ...rest] = articles;
      const leadTags = (lead.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
      let html = `
        <section class="lead-story">
          <div class="lead-kicker">${esc(lead.source_name)} · ${esc(lead.category)} ${lead.published_at ? '· ' + esc(lead.published_at) : ''}</div>
          <h2><a class="headline-link" href="${esc(lead.url)}" target="_blank" rel="noopener noreferrer">${esc(lead.title)}</a></h2>
          ${lead.curated_reason ? `<p class="summary"><strong>Why it matters:</strong> ${esc(lead.curated_reason)}</p>` : ''}
          <p class="summary">${esc(lead.summary || 'Open article to read full dispatch.')}</p>
          <div class="tags">${leadTags}</div>
        </section>
      `;

      html += '<section class="grid">';
      for (const art of rest) {
        const tags = (art.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
        html += `
          <article class="card">
            <div>
              <div class="meta">${esc(art.source_name)}${art.published_at ? ' · ' + esc(art.published_at) : ''} · Score ${art.score}</div>
              <h3><a class="headline-link" href="${esc(art.url)}" target="_blank" rel="noopener noreferrer">${esc(art.title)}</a></h3>
              <p class="summary">${esc(art.summary || '')}</p>
            </div>
            <div class="tags">${tags}</div>
          </article>
        `;
      }
      html += '</section>';
      root.innerHTML = html;
    }

    document.getElementById('categoryTabs').addEventListener('click', (e) => {
      const btn = e.target.closest('.tab');
      if (!btn) return;
      document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.category = btn.dataset.cat;
      loadFeed();
    });

    let searchTimer;
    document.getElementById('searchBox').addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.q = e.target.value;
        loadFeed();
      }, 220);
    });

    document.getElementById('refreshBtn').addEventListener('click', async () => {
      const btn = document.getElementById('refreshBtn');
      btn.disabled = true;
      btn.textContent = 'Refreshing...';
      try {
        if (!STATIC_MODE) {
          await fetch('/api/refresh', { method: 'POST' });
        }
        await loadFeed();
      } finally {
        btn.disabled = false;
        btn.innerHTML = '&#8635; Refresh Feed';
      }
    });

    document.getElementById('themeBtn').addEventListener('click', () => {
      const curr = document.documentElement.getAttribute('data-theme');
      const next = curr === 'paper' ? 'dark' : 'paper';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('dispatch_theme', next);
    });

    loadFeed();
    setInterval(loadFeed, 60000);
    setInterval(updateCountdown, 1000);
  </script>
</body>
</html>
"""


def render_dashboard_html(static_mode: bool = False) -> str:
    """Render the WSJ-style dashboard for live server or static cloud hosting."""
    return DASHBOARD_HTML.replace("__STATIC_MODE__", "true" if static_mode else "false")


class FeedServerState:
    """Thread-safe coordinator for 24/7 scraping and HTTP API queries."""

    def __init__(
        self,
        config_path: Path,
        db_path: Path,
        output_dir: Path,
        interval_seconds: int = 900,
        topic: str = "",
        use_gemini: bool = False,
        fetch_bodies: bool = False,
        scrape_fn=run_scrape_cycle,
    ):
        self.config_path = config_path
        self.db_path = db_path
        self.output_dir = output_dir
        self.interval_seconds = max(60, interval_seconds)
        self.topic = topic
        self.use_gemini = use_gemini
        self.fetch_bodies = fetch_bodies
        self.scrape_fn = scrape_fn

        self.storage = FeedStorage(db_path)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self.is_scraping = False
        self.last_error = ""
        self.next_scrape_at = (
            datetime.now(timezone.utc) + timedelta(seconds=self.interval_seconds)
        ).isoformat()

    def trigger_scrape(self) -> dict:
        """Run one scrape cycle safely under lock."""
        with self._lock:
            self.is_scraping = True
            self.last_error = ""
            try:
                result = self.scrape_fn(
                    config_path=self.config_path,
                    db_path=self.db_path,
                    output_dir=self.output_dir,
                    topic=self.topic,
                    limit=25,
                    use_gemini=self.use_gemini,
                    discover=False,
                    fetch_bodies=self.fetch_bodies,
                    include_seen=True,
                    archive_all=True,
                )
                logger.info(
                    "Scrape finished: %d unique articles (%d newly archived, %d warnings)",
                    result.total_collected,
                    result.new_added,
                    len(result.errors),
                )
                return {
                    "ok": True,
                    "total_collected": result.total_collected,
                    "new_added": result.new_added,
                    "warnings": len(result.errors),
                }
            except Exception as exc:
                self.last_error = str(exc)
                logger.exception("Scrape failed: %s", exc)
                return {"ok": False, "error": str(exc)}
            finally:
                self.is_scraping = False
                self.next_scrape_at = (
                    datetime.now(timezone.utc) + timedelta(seconds=self.interval_seconds)
                ).isoformat()

    def get_status(self) -> dict:
        status = self.storage.get_status()
        status.update(
            {
                "is_scraping": self.is_scraping,
                "interval_seconds": self.interval_seconds,
                "next_scrape_at": self.next_scrape_at,
                "last_error": self.last_error,
            }
        )
        return status

    def start_scheduler(self, scrape_immediately: bool = False) -> threading.Thread:
        """Start the 24/7 background scrape thread."""

        def _loop() -> None:
            if scrape_immediately or self.storage.get_status()["total_archived"] == 0:
                self.trigger_scrape()
            while not self._stop_event.wait(self.interval_seconds):
                self.trigger_scrape()

        thread = threading.Thread(target=_loop, name="scraper-24x7", daemon=True)
        thread.start()
        return thread

    def ensure_fresh_if_stale(self) -> None:
        """If DB is empty or stale beyond interval (e.g., Cloud Run cold start), scrape now."""
        status = self.storage.get_status()
        last_run = status.get("last_run")
        if status.get("total_archived", 0) == 0 or not last_run:
            self.trigger_scrape()
            return
        try:
            ran_dt = datetime.fromisoformat(last_run["ran_at"])
            age = (datetime.now(timezone.utc) - ran_dt).total_seconds()
            if age > self.interval_seconds and not self.is_scraping:
                self.trigger_scrape()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop_event.set()


def make_handler(state: FeedServerState):
    """Create a request handler bound to FeedServerState."""

    class FeedHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            logger.debug(format, *args)

        def _send_json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html_text: str) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_html(render_dashboard_html(static_mode=False))
                return

            if parsed.path == "/api/feed":
                state.ensure_fresh_if_stale()
                qs = parse_qs(parsed.query)
                category = qs.get("category", ["all"])[0]
                q = qs.get("q", [""])[0]
                try:
                    limit = int(qs.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                articles = state.storage.query_feed(category=category, query=q, limit=limit)
                self._send_json({"count": len(articles), "articles": articles})
                return

            if parsed.path == "/api/status":
                self._send_json(state.get_status())
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/refresh":
                outcome = state.trigger_scrape()
                status_code = HTTPStatus.OK if outcome.get("ok") else HTTPStatus.INTERNAL_SERVER_ERROR
                self._send_json(outcome, status=status_code)
                return
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return FeedHTTPHandler


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    env_port = os.environ.get("PORT", "").strip()
    default_port = int(env_port) if env_port.isdigit() else 8787
    default_host = "0.0.0.0" if env_port else "127.0.0.1"

    parser = argparse.ArgumentParser(
        description="Run the 24/7 curated blog & news scraper with a WSJ-style web reader."
    )
    parser.add_argument("--host", default=default_host, help=f"Bind address (default: {default_host})")
    parser.add_argument("--port", type=int, default=default_port, help=f"HTTP port (default: {default_port})")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("SCRAPE_INTERVAL_MINUTES", "15")),
        help="Minutes between automatic 24/7 scrapes (default: 15)",
    )
    parser.add_argument("--topic", default=os.environ.get("SCRAPE_TOPIC", ""), help="Optional focus topic")
    parser.add_argument(
        "--use-gemini",
        action="store_true",
        default=os.environ.get("USE_GEMINI", "").lower() in ("1", "true", "yes"),
        help="Enable Gemini curation when GEMINI_API_KEY is set",
    )
    parser.add_argument("--fetch-bodies", action="store_true", help="Fetch deeper article snippets")
    parser.add_argument("--scrape-on-start", action="store_true", help="Run an immediate scrape on startup")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    data_dir = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
    output_dir = Path(os.environ.get("OUTPUT_DIR", str(BASE_DIR / "output")))
    state = FeedServerState(
        config_path=BASE_DIR / "sources.json",
        db_path=data_dir / "feed_cache.db",
        output_dir=output_dir,
        interval_seconds=args.interval * 60,
        topic=args.topic,
        use_gemini=args.use_gemini,
        fetch_bodies=args.fetch_bodies,
    )
    state.start_scheduler(scrape_immediately=args.scrape_on_start)

    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))

    def _shutdown(signum, frame):
        logger.info("Shutting down 24/7 feed server...")
        state.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    logger.info(
        "Curated Dispatch 24/7 server listening at http://%s:%d (interval=%dm)",
        args.host,
        args.port,
        args.interval,
    )
    try:
        server.serve_forever()
    finally:
        state.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
