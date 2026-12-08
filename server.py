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

from scraper.fetchers import fetch_article_details
from scraper.filters import derive_key_points
from scraper.models import Article
from scraper.pipeline import run_scrape_cycle
from scraper.storage import FeedStorage, article_slug, render_article_page_html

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
    .card-footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 0.5rem;
      margin-top: 0.65rem;
    }
    .card {
      cursor: pointer;
      transition: border-color 0.15s ease, transform 0.12s ease;
    }
    .card:hover {
      border-color: var(--accent);
      transform: translateY(-1px);
    }
    .badge-depth {
      display: inline-block;
      font-size: 0.68rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      padding: 0.1rem 0.42rem;
      border-radius: 3px;
      background: var(--tag-bg);
      color: var(--accent);
      margin-left: 0.35rem;
    }
    .why-box {
      border-left: 3px solid var(--accent);
      background: var(--tag-bg);
      padding: 0.55rem 0.85rem;
      margin: 0.55rem 0 0.75rem;
      font-size: 0.9rem;
    }
    .takeaways-box {
      border: 1px solid var(--border);
      background: var(--bg);
      padding: 0.65rem 0.9rem;
      margin: 0.65rem 0 0.85rem;
      font-size: 0.88rem;
    }
    .takeaways-box ul {
      margin: 0.35rem 0 0;
      padding-left: 1.2rem;
    }
    .takeaways-box li { margin-bottom: 0.25rem; }
    .card-takeaway {
      font-size: 0.82rem;
      color: var(--text);
      margin: 0.35rem 0 0.5rem;
      padding-left: 0.65rem;
      border-left: 2px solid var(--border);
    }
    .read-btn {
      border: none;
      background: transparent;
      color: var(--accent);
      font-size: 0.82rem;
      font-weight: 700;
      padding: 0;
      cursor: pointer;
      white-space: nowrap;
      text-decoration: none;
    }
    .read-btn:hover { text-decoration: underline; }
    .card-actions {
      display: flex;
      align-items: center;
      gap: 0.65rem;
      flex-shrink: 0;
    }
    .peek-btn {
      border: 1px solid var(--border);
      background: transparent;
      color: var(--muted);
      font-size: 0.75rem;
      font-weight: 600;
      padding: 0.16rem 0.5rem;
      border-radius: 4px;
      cursor: pointer;
      white-space: nowrap;
    }
    .peek-btn:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .load-more-wrap {
      display: flex;
      justify-content: center;
      align-items: center;
      gap: 0.9rem;
      margin-top: 1.5rem;
    }
    .briefs-list {
      display: flex;
      flex-direction: column;
      gap: 1.2rem;
    }
    .brief-article {
      background: var(--surface);
      border: 1px solid var(--border);
      border-top: 3px solid var(--border-strong);
      padding: 1.35rem 1.5rem;
    }
    .brief-article h2 {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.45rem;
      line-height: 1.25;
      margin: 0.35rem 0 0.6rem;
    }
    .brief-body {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1rem;
      line-height: 1.68;
      margin-top: 0.75rem;
    }
    .brief-body h3, .modal-body h3 {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 1.15rem;
      margin: 1.15rem 0 0.45rem;
    }
    .brief-body h4, .modal-body h4 {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 1.02rem;
      margin: 1rem 0 0.4rem;
    }
    .brief-body blockquote, .modal-body blockquote {
      border-left: 3px solid var(--accent);
      margin: 0.85rem 0;
      padding: 0.35rem 0.95rem;
      color: var(--muted);
      font-style: italic;
      background: var(--tag-bg);
    }
    .brief-body pre, .modal-body pre {
      background: var(--tag-bg);
      border: 1px solid var(--border);
      padding: 0.75rem 0.9rem;
      overflow-x: auto;
      font-size: 0.84rem;
      line-height: 1.45;
      border-radius: 4px;
    }
    .brief-body ul, .modal-body ul {
      margin: 0.5rem 0 1rem;
      padding-left: 1.35rem;
    }
    .brief-body li, .modal-body li {
      font-family: Georgia, "Times New Roman", Times, serif;
      margin-bottom: 0.35rem;
      line-height: 1.6;
    }
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.68);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 1rem;
      z-index: 1000;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      background: var(--surface);
      color: var(--text);
      border: 1px solid var(--border);
      border-top: 4px solid var(--border-strong);
      max-width: 820px;
      width: 100%;
      max-height: 90vh;
      overflow-y: auto;
      padding: 1.45rem 1.85rem;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35);
    }
    .modal-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.65rem;
      margin-bottom: 0.5rem;
    }
    .modal-nav {
      display: flex;
      align-items: center;
      gap: 0.4rem;
    }
    .modal h2 {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.65rem;
      line-height: 1.24;
      margin: 0.35rem 0 0.75rem;
    }
    .modal-hero {
      width: 100%;
      max-height: 300px;
      object-fit: cover;
      border: 1px solid var(--border);
      margin: 0.4rem 0 1rem;
    }
    .modal-loading {
      font-size: 0.85rem;
      color: var(--accent);
      margin-bottom: 0.75rem;
      font-style: italic;
    }
    .modal-body p {
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.05rem;
      line-height: 1.72;
      margin: 0 0 1rem;
    }
    .modal-actions {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.75rem;
      border-top: 1px solid var(--border);
      padding-top: 1rem;
      margin-top: 1.15rem;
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
        <button class="btn secondary" id="viewBtn" title="Switch between Cards and Full Briefs">View: Cards</button>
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

  <div class="modal-backdrop" id="readerModal" role="dialog" aria-modal="true">
    <div class="modal">
      <div class="modal-top">
        <span class="meta" id="modalMeta"></span>
        <div class="modal-nav">
          <button class="btn secondary" id="prevStoryBtn" title="Previous story (&larr;)">&larr; Prev</button>
          <button class="btn secondary" id="nextStoryBtn" title="Next story (&rarr;)">Next &rarr;</button>
          <button class="btn secondary" id="copyStoryBtn">Copy</button>
          <button class="btn secondary" id="closeModalBtn">Close (Esc)</button>
        </div>
      </div>
      <h2 id="modalTitle"></h2>
      <div id="modalLoading" class="modal-loading" style="display:none;">Fetching full story details from source...</div>
      <div id="modalExtras"></div>
      <div class="modal-body" id="modalBody"></div>
      <div class="modal-actions">
        <div class="tags" id="modalTags"></div>
        <div class="card-actions">
          <a class="btn" id="modalPageLink" href="#" style="text-decoration:none;">Open Dedicated Page &rarr;</a>
          <a class="btn secondary" id="modalSourceLink" href="#" target="_blank" rel="noopener noreferrer" style="text-decoration:none;">Reference Source &#8599;</a>
        </div>
      </div>
    </div>
  </div>

  <script>
    const STATIC_MODE = __STATIC_MODE__;
    const savedView = localStorage.getItem('dispatch_view') || 'cards';
    const state = {
      category: 'all',
      q: '',
      nextScrapeIso: null,
      allStaticArticles: [],
      visibleArticles: [],
      totalAvailable: 0,
      visibleCount: 60,
      pageSize: 60,
      viewMode: savedView,
      activeIdx: -1
    };

    function applyCategoryFromHash() {
      const m = (location.hash || '').match(/cat=([a-z0-9_]+)/i);
      if (!m) return;
      const targetCat = m[1];
      const btn = document.querySelector(`.tab[data-cat="${targetCat}"]`);
      if (btn) {
        document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        state.category = targetCat;
      }
    }
    applyCategoryFromHash();

    const savedTheme = localStorage.getItem('dispatch_theme') || 'paper';
    document.documentElement.setAttribute('data-theme', savedTheme);
    document.getElementById('viewBtn').textContent = state.viewMode === 'briefs' ? 'View: Full Briefs' : 'View: Cards';
    document.getElementById('todayLabel').textContent = new Date().toLocaleDateString(undefined, {
      weekday: 'long', year: 'numeric', month: 'long', day: 'numeric'
    });

    function esc(str) {
      const div = document.createElement('div');
      div.textContent = str || '';
      return div.innerHTML;
    }

    function articlePageHref(art) {
      if (art.page_url) return art.page_url;
      if (art.slug) return 'articles/' + art.slug + '.html';
      return art.url || '#';
    }

    function readMins(art) {
      if (art.read_minutes) return art.read_minutes;
      const words = ((art.full_text || art.summary || '').trim().split(/\s+/).filter(Boolean)).length;
      return Math.max(1, Math.round(words / 220));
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
        const hay = `${art.title} ${art.summary} ${art.full_text || ''} ${art.curated_reason || ''} ${art.author || ''} ${art.source_name} ${(art.tags || []).join(' ')} ${(art.key_points || []).join(' ')}`.toLowerCase();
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
        const matched = filterStaticArticles(state.allStaticArticles);
        state.totalAvailable = matched.length;
        renderFeed(matched.slice(0, state.visibleCount));
        return;
      }

      const params = new URLSearchParams({
        category: state.category,
        q: state.q,
        limit: String(state.visibleCount)
      });
      const [feedRes, statusRes] = await Promise.all([
        fetch('/api/feed?' + params.toString()),
        fetch('/api/status')
      ]);
      const feedData = await feedRes.json();
      const statusData = await statusRes.json();
      state.totalAvailable = feedData.total ?? (feedData.articles || []).length;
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

    function renderStructuredBlocks(containerEl, text) {
      containerEl.innerHTML = '';
      const blocks = (text || '').split(/\n\n+/).map(b => b.trim()).filter(Boolean);
      let listEl = null;
      const flushList = () => {
        if (listEl) {
          containerEl.appendChild(listEl);
          listEl = null;
        }
      };

      for (const block of blocks) {
        if (block.startsWith('- ') || block.startsWith('* ')) {
          if (!listEl) listEl = document.createElement('ul');
          for (const line of block.split(/\n/)) {
            const itemTxt = line.replace(/^[-*]\s+/, '').trim();
            if (itemTxt) {
              const li = document.createElement('li');
              li.textContent = itemTxt;
              listEl.appendChild(li);
            }
          }
          continue;
        }
        flushList();
        if (block.startsWith('### ')) {
          const h4 = document.createElement('h4');
          h4.textContent = block.slice(4).trim();
          containerEl.appendChild(h4);
        } else if (block.startsWith('## ')) {
          const h3 = document.createElement('h3');
          h3.textContent = block.slice(3).trim();
          containerEl.appendChild(h3);
        } else if (block.startsWith('> ')) {
          const bq = document.createElement('blockquote');
          bq.textContent = block.slice(2).trim();
          containerEl.appendChild(bq);
        } else if (block.startsWith('```') && block.endsWith('```')) {
          const pre = document.createElement('pre');
          const code = document.createElement('code');
          code.textContent = block.slice(3, -3).replace(/^\n+|\n+$/g, '');
          pre.appendChild(code);
          containerEl.appendChild(pre);
        } else {
          const p = document.createElement('p');
          p.textContent = block;
          containerEl.appendChild(p);
        }
      }
      flushList();
    }

    function renderArticleExtras(art) {
      let html = '';
      if (art.image_url) {
        html += `<img class="modal-hero" src="${esc(art.image_url)}" alt="" loading="lazy" onerror="this.style.display='none'">`;
      }
      if (art.curated_reason) {
        html += `<div class="why-box"><strong>Why it matters:</strong> ${esc(art.curated_reason)}</div>`;
      }
      const kps = art.key_points || [];
      if (kps.length) {
        html += `<div class="takeaways-box"><strong>Key Takeaways</strong><ul>${kps.map(k => `<li>${esc(k)}</li>`).join('')}</ul></div>`;
      }
      return html;
    }

    function populateReaderModal(art) {
      const mins = readMins(art);
      const authorPart = art.author ? ` · By ${art.author}` : '';
      const datePart = art.published_at ? ` · ${art.published_at}` : '';
      document.getElementById('modalMeta').textContent =
        `${art.source_name} · ${art.category}${authorPart}${datePart} · ~${mins} min read`;
      document.getElementById('modalTitle').textContent = art.title;
      document.getElementById('modalExtras').innerHTML = renderArticleExtras(art);

      const bodyText = (art.full_text && art.full_text.trim()) || art.summary || 'Open the dedicated news page below for the full dispatch.';
      renderStructuredBlocks(document.getElementById('modalBody'), bodyText);
      document.getElementById('modalTags').innerHTML = (art.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
      document.getElementById('modalPageLink').href = articlePageHref(art);
      document.getElementById('modalSourceLink').href = art.canonical_url || art.url;
      document.getElementById('prevStoryBtn').disabled = state.activeIdx <= 0;
      document.getElementById('nextStoryBtn').disabled = state.activeIdx >= state.visibleArticles.length - 1;
    }

    async function openReader(idx) {
      const art = state.visibleArticles[idx];
      if (!art) return;
      state.activeIdx = idx;
      populateReaderModal(art);
      document.getElementById('readerModal').classList.add('open');
      document.getElementById('readerModal').querySelector('.modal').scrollTop = 0;

      const loadingEl = document.getElementById('modalLoading');
      if (!STATIC_MODE && (!art.full_text || art.full_text.length < 350)) {
        loadingEl.style.display = 'block';
        try {
          const res = await fetch('/api/article?url=' + encodeURIComponent(art.url));
          if (res.ok) {
            const data = await res.json();
            if (data.article && state.activeIdx === idx) {
              state.visibleArticles[idx] = data.article;
              populateReaderModal(data.article);
            }
          }
        } catch (e) {
          // keep current content
        } finally {
          loadingEl.style.display = 'none';
        }
      } else if (STATIC_MODE && !art.full_text && art.page_url) {
        loadingEl.style.display = 'block';
        try {
          const res = await fetch(art.page_url);
          if (res.ok && state.activeIdx === idx) {
            const doc = new DOMParser().parseFromString(await res.text(), 'text/html');
            const bodyEl = doc.querySelector('.article-body');
            if (bodyEl) {
              document.getElementById('modalBody').innerHTML = bodyEl.innerHTML;
            }
          }
        } catch (e) {
          // keep summary
        } finally {
          loadingEl.style.display = 'none';
        }
      } else {
        loadingEl.style.display = 'none';
      }
    }

    function closeReader() {
      document.getElementById('readerModal').classList.remove('open');
      state.activeIdx = -1;
    }

    document.getElementById('closeModalBtn').addEventListener('click', closeReader);
    document.getElementById('prevStoryBtn').addEventListener('click', () => {
      if (state.activeIdx > 0) openReader(state.activeIdx - 1);
    });
    document.getElementById('nextStoryBtn').addEventListener('click', () => {
      if (state.activeIdx < state.visibleArticles.length - 1) openReader(state.activeIdx + 1);
    });
    document.getElementById('copyStoryBtn').addEventListener('click', async () => {
      const art = state.visibleArticles[state.activeIdx];
      if (!art) return;
      const text = `${art.title}\n${art.source_name} (${art.canonical_url || art.url})\n\n${art.full_text || art.summary || ''}`;
      try {
        await navigator.clipboard.writeText(text);
        const btn = document.getElementById('copyStoryBtn');
        btn.textContent = 'Copied!';
        setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
      } catch (e) {}
    });
    document.getElementById('readerModal').addEventListener('click', (e) => {
      if (e.target.id === 'readerModal') closeReader();
    });
    document.addEventListener('keydown', (e) => {
      if (!document.getElementById('readerModal').classList.contains('open')) return;
      if (e.key === 'Escape') closeReader();
      if (e.key === 'ArrowLeft' && state.activeIdx > 0) openReader(state.activeIdx - 1);
      if (e.key === 'ArrowRight' && state.activeIdx < state.visibleArticles.length - 1) openReader(state.activeIdx + 1);
    });

    function buildPreviewText(art) {
      if (art.summary && art.summary.trim().toLowerCase() !== 'comments') return art.summary;
      if (art.full_text) {
        const clean = art.full_text.replace(/^#+\s*/gm, '').replace(/\s+/g, ' ').trim();
        return clean.slice(0, 320) + (clean.length > 320 ? '...' : '');
      }
      return 'Open dispatch to read full story.';
    }

    function loadMoreStories() {
      state.visibleCount += state.pageSize;
      if (STATIC_MODE) {
        const matched = filterStaticArticles(state.allStaticArticles);
        state.totalAvailable = matched.length;
        renderFeed(matched.slice(0, state.visibleCount));
      } else {
        loadFeed();
      }
    }

    function renderLoadMoreFooter(shownCount) {
      if (!state.totalAvailable || shownCount >= state.totalAvailable) {
        return state.totalAvailable ? `<div class="load-more-wrap"><span class="meta">Showing all ${shownCount} matching dedicated news pages</span></div>` : '';
      }
      const remaining = state.totalAvailable - shownCount;
      return `
        <div class="load-more-wrap">
          <span class="meta">Showing ${shownCount} of ${state.totalAvailable} stories</span>
          <button class="btn" onclick="loadMoreStories()">Load More (+${Math.min(state.pageSize, remaining)})</button>
        </div>
      `;
    }

    function renderFeed(articles) {
      state.visibleArticles = articles;
      const root = document.getElementById('feedContainer');
      if (!articles.length) {
        root.innerHTML = '<div class="empty">No matching stories yet. Click <strong>Refresh Feed</strong> or clear filters.</div>';
        return;
      }

      if (state.viewMode === 'briefs') {
        let html = '<section class="briefs-list">';
        articles.forEach((art, idx) => {
          const pageHref = articlePageHref(art);
          const tags = (art.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
          const mins = readMins(art);
          const authorPart = art.author ? ` · By ${esc(art.author)}` : '';
          const bodyHtmlHolderId = `brief-body-${idx}`;
          html += `
            <article class="brief-article">
              <div class="meta">${esc(art.source_name)} · ${esc(art.category)}${authorPart}${art.published_at ? ' · ' + esc(art.published_at) : ''} · ~${mins} min read</div>
              <h2><a class="headline-link" href="${esc(pageHref)}">${esc(art.title)}</a></h2>
              ${renderArticleExtras(art)}
              <div class="brief-body" id="${bodyHtmlHolderId}"></div>
              <div class="card-footer">
                <div class="tags">${tags}</div>
                <div class="card-actions">
                  <button class="peek-btn" onclick="openReader(${idx})">Quick Peek</button>
                  <a class="read-btn" href="${esc(pageHref)}">Dedicated News Page &rarr;</a>
                </div>
              </div>
            </article>
          `;
        });
        html += '</section>' + renderLoadMoreFooter(articles.length);
        root.innerHTML = html;
        articles.forEach((art, idx) => {
          const el = document.getElementById(`brief-body-${idx}`);
          if (el) {
            renderStructuredBlocks(el, (art.full_text && art.full_text.trim()) || art.summary || '');
          }
        });
        return;
      }

      const [lead, ...rest] = articles;
      const leadPageHref = articlePageHref(lead);
      const leadTags = (lead.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
      const leadMins = readMins(lead);
      const leadAuthor = lead.author ? ` · By ${esc(lead.author)}` : '';
      const leadBlocks = (lead.full_text && lead.full_text.length > (lead.summary || '').length)
        ? lead.full_text.split(/\n\n+/).filter(b => !b.startsWith('#') && !b.startsWith('```')).slice(0, 2)
        : [buildPreviewText(lead)];
      const leadKps = (lead.key_points || []).slice(0, 3);
      let html = `
        <section class="lead-story" onclick="if (!event.target.closest('a,button')) window.location.href='${esc(leadPageHref)}';" style="cursor:pointer;">
          <div class="lead-kicker">${esc(lead.source_name)} · ${esc(lead.category)}${leadAuthor}${lead.published_at ? ' · ' + esc(lead.published_at) : ''} · ~${leadMins} min read</div>
          <h2><a class="headline-link" href="${esc(leadPageHref)}">${esc(lead.title)}</a></h2>
          ${lead.curated_reason ? `<div class="why-box"><strong>Why it matters:</strong> ${esc(lead.curated_reason)}</div>` : ''}
          ${leadBlocks.map(p => `<p class="summary">${esc(p)}</p>`).join('')}
          ${leadKps.length ? `<div class="takeaways-box"><strong>Key Takeaways</strong><ul>${leadKps.map(k => `<li>${esc(k)}</li>`).join('')}</ul></div>` : ''}
          <div class="card-footer">
            <div class="tags">${leadTags}</div>
            <div class="card-actions">
              <button class="peek-btn" onclick="openReader(0)">Quick Peek</button>
              <a class="read-btn" href="${esc(leadPageHref)}">Read Dedicated Page &rarr;</a>
            </div>
          </div>
        </section>
      `;

      html += '<section class="grid">';
      rest.forEach((art, i) => {
        const idx = i + 1;
        const pageHref = articlePageHref(art);
        const tags = (art.tags || []).map(t => `<span class="tag">${esc(t)}</span>`).join('');
        const preview = buildPreviewText(art);
        const hasFull = (art.word_count && art.word_count > 120) || (art.full_text && art.full_text.length > (art.summary || '').length + 40);
        const mins = readMins(art);
        const firstKp = (art.key_points && art.key_points[0]) ? art.key_points[0] : '';
        const depthBadge = hasFull ? `<span class="badge-depth">Full · ${mins}m</span>` : `<span class="badge-depth">Brief</span>`;
        html += `
          <article class="card" onclick="if (!event.target.closest('a,button')) window.location.href='${esc(pageHref)}';">
            <div>
              <div class="meta">${esc(art.source_name)}${art.published_at ? ' · ' + esc(art.published_at) : ''}${depthBadge}</div>
              <h3><a class="headline-link" href="${esc(pageHref)}">${esc(art.title)}</a></h3>
              ${art.curated_reason ? `<div class="card-takeaway"><strong>Why:</strong> ${esc(art.curated_reason)}</div>` : ''}
              <p class="summary">${esc(preview)}</p>
              ${!art.curated_reason && firstKp && firstKp !== preview ? `<div class="card-takeaway">${esc(firstKp)}</div>` : ''}
            </div>
            <div class="card-footer">
              <div class="tags">${tags}</div>
              <div class="card-actions">
                <button class="peek-btn" onclick="openReader(${idx})">Peek</button>
                <a class="read-btn" href="${esc(pageHref)}">${hasFull ? 'Read Story &rarr;' : 'Open Page &rarr;'}</a>
              </div>
            </div>
          </article>
        `;
      });
      html += '</section>' + renderLoadMoreFooter(articles.length);
      root.innerHTML = html;
    }

    document.getElementById('categoryTabs').addEventListener('click', (e) => {
      const btn = e.target.closest('.tab');
      if (!btn) return;
      document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.category = btn.dataset.cat;
      state.visibleCount = state.pageSize;
      if (state.category === 'all') {
        history.replaceState(null, '', location.pathname + location.search);
      } else {
        history.replaceState(null, '', '#cat=' + state.category);
      }
      loadFeed();
    });

    window.addEventListener('hashchange', () => {
      applyCategoryFromHash();
      state.visibleCount = state.pageSize;
      loadFeed();
    });

    let searchTimer;
    document.getElementById('searchBox').addEventListener('input', (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.q = e.target.value;
        state.visibleCount = state.pageSize;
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

    document.getElementById('viewBtn').addEventListener('click', () => {
      state.viewMode = state.viewMode === 'cards' ? 'briefs' : 'cards';
      localStorage.setItem('dispatch_view', state.viewMode);
      document.getElementById('viewBtn').textContent = state.viewMode === 'briefs' ? 'View: Full Briefs' : 'View: Cards';
      renderFeed(state.visibleArticles);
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
        fetch_bodies: bool = True,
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
                    limit=0,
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

    def get_or_enrich_article(self, url: str) -> Optional[dict]:
        """Fetch an article from SQLite and enrich full_text on demand if still thin."""
        existing = self.storage.get_article_by_url(url)
        if not existing:
            return None
        if len(existing.get("full_text", "")) >= 350 and "news.google.com" not in existing["url"]:
            return existing

        details = fetch_article_details(existing["url"])
        resolved = details.get("resolved_url") or existing["url"]
        body = details.get("full_text") or existing.get("full_text", "")
        summary = existing.get("summary", "")
        if len(summary) < 160 and details.get("summary"):
            summary = details["summary"]
        author = existing.get("author") or details.get("author", "")
        image_url = existing.get("image_url") or details.get("image_url", "")
        key_points = existing.get("key_points") or derive_key_points(existing["title"], body, summary)

        updated_art = Article(
            title=existing["title"],
            url=existing["url"],
            source_name=existing["source_name"],
            category=existing["category"],
            published_at=existing.get("published_at", ""),
            summary=summary,
            full_text=body,
            score=float(existing.get("score", 0.0)),
            tags=list(existing.get("tags") or []),
            curated_reason=existing.get("curated_reason", ""),
            author=author,
            image_url=image_url,
            key_points=key_points,
        )
        self.storage.upsert_articles([updated_art], mark_body_fetched=True)
        enriched = self.storage.get_article_by_url(existing["url"]) or existing
        if resolved and resolved != existing["url"] and "news.google.com" not in resolved:
            enriched["canonical_url"] = resolved
        return enriched

    def get_article_page_context(self, slug: str) -> Optional[dict]:
        """Load an article by slug, enrich it if thin, and gather prev/next/related context."""
        art = self.storage.get_article_by_slug(slug)
        if not art:
            return None
        if len(art.get("full_text", "")) < 350 or "news.google.com" in art.get("url", ""):
            art = self.get_or_enrich_article(art["url"]) or art

        same_cat = self.storage.query_feed(category=art.get("category"), limit=15)
        related = [c for c in same_cat if c["slug"] != art["slug"]][:4]
        if len(related) < 4:
            fallback = self.storage.query_feed(category="all", limit=15)
            seen = {art["slug"]} | {c["slug"] for c in related}
            for cand in fallback:
                if cand["slug"] not in seen:
                    seen.add(cand["slug"])
                    related.append(cand)
                    if len(related) >= 4:
                        break

        neighbors = self.storage.query_feed(category="all", limit=200)
        prev_art = None
        next_art = None
        for idx, item in enumerate(neighbors):
            if item["slug"] == art["slug"]:
                prev_art = neighbors[idx - 1] if idx > 0 else None
                next_art = neighbors[idx + 1] if idx + 1 < len(neighbors) else None
                break

        return {
            "article": art,
            "related": related,
            "prev_article": prev_art,
            "next_article": next_art,
        }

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

        def _send_html(self, html_text: str, status: int = HTTPStatus.OK) -> None:
            raw = html_text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_html(render_dashboard_html(static_mode=False))
                return

            if parsed.path.startswith("/articles/"):
                slug = parsed.path[len("/articles/"):].strip("/")
                ctx = state.get_article_page_context(slug) if slug else None
                if not ctx:
                    self._send_html(
                        "<!DOCTYPE html><html><body><h1>404 — Dispatch Not Found</h1>"
                        '<p><a href="../index.html">Return to The Curated Dispatch</a></p></body></html>',
                        status=HTTPStatus.NOT_FOUND,
                    )
                    return
                page_html = render_article_page_html(
                    ctx["article"],
                    related=ctx["related"],
                    prev_article=ctx["prev_article"],
                    next_article=ctx["next_article"],
                    home_href="../index.html",
                    page_prefix="",
                )
                self._send_html(page_html)
                return

            if parsed.path == "/api/feed":
                state.ensure_fresh_if_stale()
                qs = parse_qs(parsed.query)
                category = qs.get("category", ["all"])[0]
                q = qs.get("q", [""])[0]
                try:
                    limit = int(qs.get("limit", ["60"])[0])
                except ValueError:
                    limit = 60
                try:
                    offset = max(0, int(qs.get("offset", ["0"])[0]))
                except ValueError:
                    offset = 0
                total = state.storage.count_feed(category=category, query=q)
                articles = state.storage.query_feed(category=category, query=q, limit=limit, offset=offset)
                self._send_json({"count": len(articles), "total": total, "articles": articles})
                return

            if parsed.path == "/api/article":
                qs = parse_qs(parsed.query)
                target_url = qs.get("url", [""])[0].strip()
                if not target_url:
                    self._send_json({"error": "Missing url parameter"}, status=HTTPStatus.BAD_REQUEST)
                    return
                article = state.get_or_enrich_article(target_url)
                if not article:
                    self._send_json({"error": "Article not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"article": article})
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
    parser.add_argument(
        "--fetch-bodies",
        action="store_true",
        default=True,
        help="Fetch full article pages for richer in-page reading (default: enabled)",
    )
    parser.add_argument(
        "--no-fetch-bodies",
        action="store_false",
        dest="fetch_bodies",
        help="Disable fetching full article pages (faster headline-only mode)",
    )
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
