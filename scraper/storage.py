"""SQLite deduplication/archive store and Markdown/HTML/JSON feed exporters."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import re
import sqlite3
from typing import Optional

from scraper.models import Article


def article_slug(url: str, title: str = "") -> str:
    """Return a deterministic, URL-safe filename slug for an article's dedicated page."""
    url_hash = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()[:10]
    ascii_title = (title or "").lower().encode("ascii", "ignore").decode("ascii")
    base = re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")[:54].rstrip("-")
    return f"{base}-{url_hash}" if base else f"story-{url_hash}"


def category_tab_key(category: str) -> str:
    """Map an internal source category to the dashboard tab identifier."""
    if category in {"cs_tech", "cybersecurity", "investigative"}:
        return "cs_cyber"
    if category in {"ethiopia_news", "ethiopia_cyber"}:
        return "ethiopia"
    if category in {"tech_blogs", "global_tech"}:
        return "cs_cyber"
    return category or "all"


class FeedStorage:
    """Stores seen article URLs, full article archive, and scrape history in SQLite."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self, row_factory=None):
        conn = sqlite3.connect(self.db_path)
        if row_factory is not None:
            conn.row_factory = row_factory
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_articles (
                    url_hash TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS articles (
                    url_hash TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    published_at TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    full_text TEXT NOT NULL DEFAULT '',
                    author TEXT NOT NULL DEFAULT '',
                    image_url TEXT NOT NULL DEFAULT '',
                    key_points_json TEXT NOT NULL DEFAULT '[]',
                    score REAL NOT NULL DEFAULT 0.0,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    curated_reason TEXT NOT NULL DEFAULT '',
                    body_fetched INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
            for col_name, col_def in (
                ("full_text", "TEXT NOT NULL DEFAULT ''"),
                ("author", "TEXT NOT NULL DEFAULT ''"),
                ("image_url", "TEXT NOT NULL DEFAULT ''"),
                ("key_points_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("body_fetched", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE articles ADD COLUMN {col_name} {col_def}")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scrape_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ran_at TEXT NOT NULL,
                    total_collected INTEGER NOT NULL,
                    new_added INTEGER NOT NULL,
                    gemini_used INTEGER NOT NULL DEFAULT 0,
                    warnings_count INTEGER NOT NULL DEFAULT 0,
                    warnings_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS url_redirects (
                    orig_url TEXT PRIMARY KEY,
                    resolved_url TEXT NOT NULL
                )
                """
            )
            conn.commit()

    @staticmethod
    def _hash_url(url: str) -> str:
        return hashlib.sha256(url.strip().encode("utf-8")).hexdigest()

    def filter_unseen(self, articles: list[Article]) -> list[Article]:
        """Return only articles not previously saved in SQLite."""
        with self._connect() as conn:
            rows = conn.execute("SELECT url_hash FROM seen_articles").fetchall()
        seen_hashes = {row[0] for row in rows}
        return [a for a in articles if self._hash_url(a.url) not in seen_hashes]

    def mark_seen(self, articles: list[Article]) -> None:
        """Persist seen URLs so one-shot runs know what was already shown."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO seen_articles (url_hash, url, title, source_name, first_seen_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (self._hash_url(a.url), a.url, a.title, a.source_name, now_iso)
                    for a in articles
                ],
            )

    def upsert_articles(self, articles: list[Article], mark_body_fetched: bool = False) -> int:
        """Insert or update scraped articles in the 24/7 archive. Returns count of newly inserted rows."""
        if not articles:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            existing_rows = conn.execute("SELECT url_hash FROM articles").fetchall()
            existing = {r[0] for r in existing_rows}

            new_count = 0
            for art in articles:
                uhash = self._hash_url(art.url)
                if uhash not in existing:
                    new_count += 1
                    existing.add(uhash)
                is_fetched = 1 if (
                    "news.google.com" not in art.url
                    and (
                        len(art.full_text) >= 400
                        or (mark_body_fetched and getattr(art, "_fetch_ok", True))
                    )
                ) else 0
                conn.execute(
                    """
                    INSERT INTO articles (
                        url_hash, url, title, source_name, category, published_at,
                        summary, full_text, author, image_url, key_points_json,
                        score, tags_json, curated_reason, body_fetched, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url_hash) DO UPDATE SET
                        title = excluded.title,
                        published_at = CASE WHEN excluded.published_at != '' THEN excluded.published_at ELSE articles.published_at END,
                        summary = CASE WHEN length(excluded.summary) > length(articles.summary) THEN excluded.summary ELSE articles.summary END,
                        full_text = CASE WHEN length(excluded.full_text) > length(articles.full_text) THEN excluded.full_text ELSE articles.full_text END,
                        author = CASE WHEN excluded.author != '' THEN excluded.author ELSE articles.author END,
                        image_url = CASE WHEN excluded.image_url != '' THEN excluded.image_url ELSE articles.image_url END,
                        key_points_json = CASE WHEN excluded.key_points_json != '[]' THEN excluded.key_points_json ELSE articles.key_points_json END,
                        score = MAX(articles.score, excluded.score),
                        tags_json = CASE WHEN excluded.tags_json != '[]' THEN excluded.tags_json ELSE articles.tags_json END,
                        curated_reason = CASE WHEN excluded.curated_reason != '' THEN excluded.curated_reason ELSE articles.curated_reason END,
                        body_fetched = MAX(articles.body_fetched, excluded.body_fetched),
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        uhash,
                        art.url,
                        art.title,
                        art.source_name,
                        art.category,
                        art.published_at,
                        art.summary,
                        art.full_text,
                        art.author,
                        art.image_url,
                        json.dumps(art.key_points, ensure_ascii=False),
                        float(art.score),
                        json.dumps(art.tags, ensure_ascii=False),
                        art.curated_reason,
                        is_fetched,
                        now_iso,
                        now_iso,
                    ),
                )
            return new_count

    def delete_urls(self, urls: list[str] | set[str]) -> int:
        """Remove articles matching exact URLs (e.g. old unresolved redirect or video URLs)."""
        if not urls:
            return 0
        hashes = [(self._hash_url(u),) for u in urls if u]
        if not hashes:
            return 0
        with self._connect() as conn:
            cur = conn.executemany("DELETE FROM articles WHERE url_hash = ?", hashes)
            return cur.rowcount

    def save_url_redirects(self, resolved_map: dict[str, str]) -> None:
        """Persist original->resolved URL mappings (e.g. Google News) to skip re-resolution."""
        pairs = [(old, new) for old, new in resolved_map.items() if old and new and old != new]
        if not pairs:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO url_redirects (orig_url, resolved_url) VALUES (?, ?)",
                pairs,
            )

    def get_url_redirects(self) -> dict[str, str]:
        """Return cached original->resolved URL mappings."""
        with self._connect() as conn:
            rows = conn.execute("SELECT orig_url, resolved_url FROM url_redirects").fetchall()
        return {r[0]: r[1] for r in rows}

    def cleanup_resolved_urls(self, resolved_map: dict[str, str]) -> int:
        """Delete old pre-redirect URLs (e.g. news.google.com) after canonical URLs are stored."""
        self.save_url_redirects(resolved_map)
        old_urls = [old for old, new in resolved_map.items() if old and new and old != new]
        return self.delete_urls(old_urls)

    def get_unfetched_archived_articles(self, limit: int = 0) -> list[Article]:
        """Return archived articles that still need body extraction or Google News resolution."""
        limit_sql = f"LIMIT {int(limit)}" if limit and limit > 0 else ""
        sql = f"""
            SELECT url, title, source_name, category, published_at, summary, full_text,
                   author, image_url, key_points_json, score, tags_json, curated_reason
            FROM articles
            WHERE (body_fetched = 0 AND length(full_text) < 400)
               OR url LIKE '%news.google.com%'
            ORDER BY substr(published_at, 1, 10) DESC, score DESC, last_seen_at DESC
            {limit_sql}
        """
        with self._connect(row_factory=sqlite3.Row) as conn:
            rows = conn.execute(sql).fetchall()
        return [
            Article(
                title=r["title"],
                url=r["url"],
                source_name=r["source_name"],
                category=r["category"],
                published_at=r["published_at"] or "",
                summary=r["summary"] or "",
                full_text=r["full_text"] or "",
                author=r["author"] or "",
                image_url=r["image_url"] or "",
                key_points=json.loads(r["key_points_json"] or "[]"),
                score=float(r["score"] or 0.0),
                tags=json.loads(r["tags_json"] or "[]"),
                curated_reason=r["curated_reason"] or "",
            )
            for r in rows
        ]

    def get_existing_rich_articles(self, min_full_len: int = 400) -> dict[str, dict]:
        """Return cached rich fields keyed by URL for articles already fetched/enriched in SQLite."""
        with self._connect(row_factory=sqlite3.Row) as conn:
            rows = conn.execute(
                """
                SELECT url, summary, full_text, author, image_url, key_points_json, curated_reason, body_fetched
                FROM articles
                WHERE (body_fetched = 1 OR length(full_text) >= ?)
                  AND url NOT LIKE '%news.google.com%'
                """,
                (min_full_len,),
            ).fetchall()
        return {
            r["url"]: {
                "summary": r["summary"],
                "full_text": r["full_text"],
                "author": r["author"],
                "image_url": r["image_url"],
                "key_points": json.loads(r["key_points_json"] or "[]"),
                "curated_reason": r["curated_reason"],
                "body_fetched": bool(r["body_fetched"]),
            }
            for r in rows
        }

    def get_article_by_url(self, url: str) -> Optional[dict]:
        """Fetch a single archived article by URL."""
        uhash = self._hash_url(url)
        with self._connect(row_factory=sqlite3.Row) as conn:
            row = conn.execute(
                """
                SELECT url, title, source_name, category, published_at, summary, full_text,
                       author, image_url, key_points_json, score, tags_json, curated_reason,
                       first_seen_at, last_seen_at
                FROM articles
                WHERE url_hash = ?
                """,
                (uhash,),
            ).fetchone()
        if not row:
            return None
        return self._row_to_dict(row)

    def get_article_by_slug(self, slug: str) -> Optional[dict]:
        """Fetch a single archived article by its dedicated page slug."""
        clean_slug = slug.strip().removesuffix(".html")
        if not clean_slug:
            return None
        tail = clean_slug.rsplit("-", 1)[-1]
        if re.fullmatch(r"[0-9a-f]{10}", tail):
            with self._connect(row_factory=sqlite3.Row) as conn:
                row = conn.execute(
                    """
                    SELECT url, title, source_name, category, published_at, summary, full_text,
                           author, image_url, key_points_json, score, tags_json, curated_reason,
                           first_seen_at, last_seen_at
                    FROM articles
                    WHERE url_hash LIKE ?
                    LIMIT 1
                    """,
                    (f"{tail}%",),
                ).fetchone()
            if row:
                return self._row_to_dict(row)
        return None

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict:
        full_text = row["full_text"] or ""
        summary = row["summary"] or ""
        words = len((full_text or summary).split())
        slug = article_slug(row["url"], row["title"])
        return {
            "url": row["url"],
            "slug": slug,
            "page_url": f"articles/{slug}.html",
            "title": row["title"],
            "source_name": row["source_name"],
            "category": row["category"],
            "published_at": row["published_at"],
            "summary": summary,
            "full_text": full_text,
            "author": row["author"] or "",
            "image_url": row["image_url"] or "",
            "key_points": json.loads(row["key_points_json"] or "[]"),
            "word_count": words,
            "read_minutes": max(1, round(words / 220)) if words else 1,
            "score": row["score"],
            "tags": json.loads(row["tags_json"] or "[]"),
            "curated_reason": row["curated_reason"] or "",
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
        }

    @staticmethod
    def _build_filter_clauses(category: Optional[str], query: str) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []

        if category and category != "all":
            if category == "ethiopia":
                clauses.append("category IN ('ethiopia_news', 'ethiopia_cyber')")
            elif category == "cs_cyber":
                clauses.append("category IN ('cs_tech', 'cybersecurity', 'investigative')")
            elif category == "tech":
                clauses.append("category IN ('cs_tech', 'tech_blogs', 'global_tech')")
            else:
                clauses.append("category = ?")
                params.append(category)

        if query.strip():
            like = f"%{query.strip()}%"
            clauses.append(
                "(title LIKE ? OR summary LIKE ? OR full_text LIKE ? OR source_name LIKE ? OR author LIKE ? OR tags_json LIKE ? OR curated_reason LIKE ?)"
            )
            params.extend([like, like, like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def count_feed(self, category: Optional[str] = None, query: str = "") -> int:
        """Count matching archived articles for a category/query."""
        where_sql, params = self._build_filter_clauses(category, query)
        with self._connect() as conn:
            row = conn.execute(f"SELECT COUNT(*) FROM articles {where_sql}", params).fetchone()
        return int(row[0]) if row else 0

    def query_feed(
        self,
        category: Optional[str] = None,
        query: str = "",
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> list[dict]:
        """Query the persistent curated feed ordered by recency & relevance score."""
        where_sql, params = self._build_filter_clauses(category, query)
        limit_sql = ""
        if limit is not None and limit > 0:
            limit_sql = "LIMIT ?"
            params.append(limit)
            if offset > 0:
                limit_sql += " OFFSET ?"
                params.append(offset)
        elif offset > 0:
            limit_sql = "LIMIT -1 OFFSET ?"
            params.append(offset)

        sql = f"""
            SELECT url, title, source_name, category, published_at, summary, full_text,
                   author, image_url, key_points_json, score, tags_json, curated_reason,
                   first_seen_at, last_seen_at
            FROM articles
            {where_sql}
            ORDER BY substr(published_at, 1, 10) DESC, score DESC, last_seen_at DESC
            {limit_sql}
        """

        with self._connect(row_factory=sqlite3.Row) as conn:
            rows = conn.execute(sql, params).fetchall()

        return [self._row_to_dict(row) for row in rows]

    def record_run(
        self,
        total_collected: int,
        new_added: int,
        gemini_used: bool,
        errors: list[dict] | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        errs = errors or []
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scrape_runs (ran_at, total_collected, new_added, gemini_used, warnings_count, warnings_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    total_collected,
                    new_added,
                    1 if gemini_used else 0,
                    len(errs),
                    json.dumps(errs, ensure_ascii=False),
                ),
            )

    def get_status(self) -> dict:
        with self._connect(row_factory=sqlite3.Row) as conn:
            total_row = conn.execute("SELECT COUNT(*) AS cnt FROM articles").fetchone()
            last_run = conn.execute(
                "SELECT ran_at, total_collected, new_added, gemini_used, warnings_count FROM scrape_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            cat_rows = conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM articles GROUP BY category"
            ).fetchall()

        return {
            "total_archived": total_row["cnt"] if total_row else 0,
            "categories": {r["category"]: r["cnt"] for r in cat_rows},
            "last_run": dict(last_run) if last_run else None,
        }


def _article_to_dict(art: Article | dict) -> dict:
    if isinstance(art, dict):
        d = dict(art)
    else:
        d = art.to_dict()
    slug = d.get("slug") or article_slug(d.get("url", ""), d.get("title", ""))
    full_text = d.get("full_text") or ""
    summary = d.get("summary") or ""
    words = d.get("word_count") or len((full_text or summary).split())
    d["slug"] = slug
    d["page_url"] = d.get("page_url") or f"articles/{slug}.html"
    d["word_count"] = words
    d["read_minutes"] = d.get("read_minutes") or (max(1, round(words / 220)) if words else 1)
    return d


def render_article_page_html(
    article: Article | dict,
    related: list[dict] | None = None,
    prev_article: dict | None = None,
    next_article: dict | None = None,
    home_href: str = "../index.html",
    page_prefix: str = "",
) -> str:
    """Render a dedicated, standalone WSJ-style editorial news page for a single article."""
    art = _article_to_dict(article)
    title = art.get("title", "Untitled Dispatch")
    source_name = art.get("source_name", "Source")
    category = art.get("category", "general")
    cat_tab = category_tab_key(category)
    author = art.get("author", "")
    published_at = art.get("published_at", "")
    summary = (art.get("summary") or "").strip()
    full_text = (art.get("full_text") or "").strip()
    curated_reason = (art.get("curated_reason") or "").strip()
    key_points = [str(kp).strip() for kp in (art.get("key_points") or []) if str(kp).strip()]
    tags = [str(t).strip() for t in (art.get("tags") or []) if str(t).strip()]
    image_url = (art.get("image_url") or "").strip()
    ext_url = (art.get("canonical_url") or art.get("url") or "#").strip()
    words = int(art.get("word_count") or 0)
    read_mins = int(art.get("read_minutes") or 1)
    score = art.get("score", 0)

    meta_parts = [html.escape(source_name), html.escape(category)]
    if author:
        meta_parts.append(f"By {html.escape(author)}")
    if published_at:
        meta_parts.append(html.escape(published_at))
    meta_parts.append(f"~{read_mins} min read ({words:,} words)")
    meta_line = " · ".join(meta_parts)

    hero_html = (
        f'<figure class="hero-wrap"><img class="hero-img" src="{html.escape(image_url)}" alt="" loading="lazy" onerror="this.parentElement.style.display=\'none\'"></figure>'
        if image_url
        else ""
    )
    why_html = (
        f'<div class="why-box"><strong>Why It Matters:</strong> {html.escape(curated_reason)}</div>'
        if curated_reason
        else ""
    )
    takeaways_html = ""
    if key_points:
        kp_lis = "".join(f"<li>{html.escape(kp)}</li>" for kp in key_points)
        takeaways_html = f'<section class="takeaways-box"><h3>Key Takeaways</h3><ul>{kp_lis}</ul></section>'

    show_summary_deck = bool(summary) and (
        not full_text or summary[:80].lower() not in full_text[:240].lower()
    )
    deck_html = f'<p class="deck">{html.escape(summary)}</p>' if show_summary_deck else ""

    if full_text and len(full_text) > len(summary) + 40:
        body_html = _render_markdown_blocks_to_html(full_text)
        coverage_note = ""
    elif full_text:
        body_html = _render_markdown_blocks_to_html(full_text)
        coverage_note = '<p class="coverage-note">Showing all free text available from the publisher feed and page extraction.</p>'
    else:
        body_html = f"<p>{html.escape(summary or 'No body text was provided by the publisher feed.')}</p>"
        coverage_note = '<p class="coverage-note">The publisher restricted full-page scraping; showing the complete available feed summary above.</p>'

    tags_html = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in (tags or ["dispatch"]))

    nav_cards = []
    if prev_article:
        p_slug = _article_to_dict(prev_article)["slug"]
        nav_cards.append(
            f'<a class="story-nav-card" href="{html.escape(page_prefix + p_slug)}.html">'
            f'<span class="nav-dir">&larr; Previous Dispatch</span>'
            f'<span class="nav-title">{html.escape(prev_article.get("title", ""))}</span></a>'
        )
    if next_article:
        n_slug = _article_to_dict(next_article)["slug"]
        nav_cards.append(
            f'<a class="story-nav-card next" href="{html.escape(page_prefix + n_slug)}.html">'
            f'<span class="nav-dir">Next Dispatch &rarr;</span>'
            f'<span class="nav-title">{html.escape(next_article.get("title", ""))}</span></a>'
        )
    prev_next_html = f'<nav class="story-nav">{"".join(nav_cards)}</nav>' if nav_cards else ""

    related_html = ""
    if related:
        rel_items = []
        for r in related[:4]:
            rd = _article_to_dict(r)
            rel_items.append(
                f'<a class="rel-card" href="{html.escape(page_prefix + rd["slug"])}.html">'
                f'<div class="rel-meta">{html.escape(rd.get("source_name", ""))} · ~{rd["read_minutes"]} min</div>'
                f'<div class="rel-title">{html.escape(rd.get("title", ""))}</div>'
                f'</a>'
            )
        related_html = (
            '<section class="related-section">'
            '<h3>More From The Curated Dispatch</h3>'
            f'<div class="related-grid">{"".join(rel_items)}</div>'
            '</section>'
        )

    copy_payload = json.dumps(
        f"{title}\n{source_name} ({ext_url})\n\n{full_text or summary}",
        ensure_ascii=False,
    ).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="paper">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)} — The Curated Dispatch</title>
  <style>
    :root {{
      --bg: #faf8f4;
      --surface: #ffffff;
      --border: #d8d2c7;
      --border-strong: #1c1917;
      --text: #18181b;
      --muted: #57534e;
      --accent: #0c4a6e;
      --tag-bg: #f1ede4;
      --tag-text: #44403c;
    }}
    html[data-theme="dark"] {{
      --bg: #0e1116;
      --surface: #161b22;
      --border: #30363d;
      --border-strong: #e6edf3;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --tag-bg: #21262d;
      --tag-text: #79c0ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      line-height: 1.6;
    }}
    .wrap {{
      max-width: 860px;
      margin: 0 auto;
      padding: 1.15rem 1.25rem 3.5rem;
    }}
    .masthead {{
      border-top: 4px solid var(--border-strong);
      border-bottom: 1px solid var(--border);
      padding: 0.7rem 0;
      margin-bottom: 1.2rem;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.75rem;
    }}
    .brand {{
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.35rem;
      font-weight: 700;
      color: var(--text);
      text-decoration: none;
      letter-spacing: -0.01em;
    }}
    .top-actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.45rem;
      align-items: center;
    }}
    .btn {{
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      padding: 0.36rem 0.75rem;
      font-size: 0.8rem;
      font-weight: 600;
      border-radius: 4px;
      cursor: pointer;
      text-decoration: none;
      display: inline-block;
    }}
    .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
    .article-shell {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-top: 3px solid var(--border-strong);
      padding: 1.75rem 2rem;
    }}
    @media (max-width: 640px) {{
      .article-shell {{ padding: 1.2rem 1.05rem; }}
    }}
    .kicker {{
      font-size: 0.78rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 0.55rem;
    }}
    h1 {{
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: clamp(1.65rem, 3.2vw, 2.35rem);
      line-height: 1.18;
      margin: 0 0 0.85rem;
    }}
    .deck {{
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.14rem;
      line-height: 1.55;
      color: var(--muted);
      margin: 0 0 1.1rem;
      padding-bottom: 0.9rem;
      border-bottom: 1px solid var(--border);
    }}
    .tags {{ display: flex; flex-wrap: wrap; gap: 0.35rem; margin-bottom: 1rem; }}
    .tag {{
      background: var(--tag-bg);
      color: var(--tag-text);
      font-size: 0.74rem;
      padding: 0.16rem 0.55rem;
      border-radius: 3px;
    }}
    .hero-wrap {{ margin: 0 0 1.25rem; }}
    .hero-img {{
      width: 100%;
      max-height: 380px;
      object-fit: cover;
      border: 1px solid var(--border);
      display: block;
    }}
    .why-box {{
      border-left: 3px solid var(--accent);
      background: var(--tag-bg);
      padding: 0.65rem 0.95rem;
      margin: 0 0 1rem;
      font-size: 0.94rem;
    }}
    .takeaways-box {{
      border: 1px solid var(--border);
      background: var(--bg);
      padding: 0.8rem 1.05rem;
      margin: 0 0 1.3rem;
      font-size: 0.92rem;
    }}
    .takeaways-box h3 {{
      margin: 0 0 0.45rem;
      font-size: 0.85rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--accent);
    }}
    .takeaways-box ul {{ margin: 0; padding-left: 1.2rem; }}
    .takeaways-box li {{ margin-bottom: 0.3rem; }}
    .article-body {{
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 1.08rem;
      line-height: 1.75;
    }}
    .article-body p {{ margin: 0 0 1.1rem; }}
    .article-body h3 {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 1.28rem;
      margin: 1.5rem 0 0.6rem;
      line-height: 1.3;
    }}
    .article-body h4 {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 1.08rem;
      margin: 1.25rem 0 0.45rem;
    }}
    .article-body blockquote {{
      border-left: 3px solid var(--accent);
      background: var(--tag-bg);
      margin: 1rem 0;
      padding: 0.55rem 1rem;
      color: var(--muted);
      font-style: italic;
    }}
    .article-body ul {{ margin: 0.6rem 0 1.15rem; padding-left: 1.4rem; }}
    .article-body li {{ margin-bottom: 0.4rem; }}
    .article-body pre {{
      background: var(--tag-bg);
      border: 1px solid var(--border);
      padding: 0.85rem 1rem;
      overflow-x: auto;
      font-size: 0.86rem;
      line-height: 1.45;
      border-radius: 4px;
    }}
    .coverage-note {{
      font-size: 0.85rem;
      color: var(--muted);
      font-style: italic;
      border-top: 1px dashed var(--border);
      padding-top: 0.75rem;
      margin-top: 1rem;
    }}
    .attribution {{
      margin-top: 1.6rem;
      padding-top: 1rem;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 0.6rem;
      font-size: 0.82rem;
      color: var(--muted);
    }}
    .story-nav {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 0.85rem;
      margin-top: 1.4rem;
    }}
    .story-nav-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 0.85rem 1rem;
      text-decoration: none;
      color: var(--text);
      display: flex;
      flex-direction: column;
      gap: 0.25rem;
    }}
    .story-nav-card:hover {{ border-color: var(--accent); }}
    .story-nav-card.next {{ text-align: right; }}
    .nav-dir {{
      font-size: 0.74rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--accent);
      font-weight: 700;
    }}
    .nav-title {{
      font-family: Georgia, "Times New Roman", Times, serif;
      font-size: 0.96rem;
      line-height: 1.3;
    }}
    .related-section {{ margin-top: 1.6rem; }}
    .related-section h3 {{
      font-size: 0.86rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      border-bottom: 1px solid var(--border);
      padding-bottom: 0.4rem;
      margin-bottom: 0.85rem;
    }}
    .related-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
      gap: 0.85rem;
    }}
    .rel-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 0.85rem 1rem;
      text-decoration: none;
      color: var(--text);
      display: block;
    }}
    .rel-card:hover {{ border-color: var(--accent); }}
    .rel-meta {{ font-size: 0.72rem; color: var(--muted); text-transform: uppercase; margin-bottom: 0.3rem; }}
    .rel-title {{ font-family: Georgia, "Times New Roman", Times, serif; font-size: 0.96rem; line-height: 1.3; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="masthead">
      <a class="brand" href="{html.escape(home_href)}">THE CURATED DISPATCH</a>
      <div class="top-actions">
        <a class="btn" href="{html.escape(home_href)}">&larr; All Dispatches</a>
        <a class="btn" href="{html.escape(home_href)}#cat={html.escape(cat_tab)}">{html.escape(category)}</a>
        <button class="btn" id="copyBtn">Copy Article</button>
        <button class="btn" id="themeBtn">Theme</button>
      </div>
    </header>

    <article class="article-shell">
      <div class="kicker">{meta_line} · Score {score}</div>
      <h1>{html.escape(title)}</h1>
      <div class="tags">{tags_html}</div>
      {deck_html}
      {hero_html}
      {why_html}
      {takeaways_html}
      <div class="article-body">
        {body_html}
      </div>
      {coverage_note}
      <footer class="attribution">
        <span>Dedicated Edition · The Curated Dispatch</span>
        <a class="btn" href="{html.escape(ext_url)}" target="_blank" rel="noopener noreferrer">Reference: {html.escape(source_name)} &#8599;</a>
      </footer>
    </article>

    {prev_next_html}
    {related_html}
  </div>
  <script>
    const savedTheme = localStorage.getItem('dispatch_theme') || 'paper';
    document.documentElement.setAttribute('data-theme', savedTheme);
    document.getElementById('themeBtn').addEventListener('click', () => {{
      const curr = document.documentElement.getAttribute('data-theme');
      const next = curr === 'paper' ? 'dark' : 'paper';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('dispatch_theme', next);
    }});
    const copyPayload = {copy_payload};
    document.getElementById('copyBtn').addEventListener('click', async () => {{
      try {{
        await navigator.clipboard.writeText(copyPayload);
        const btn = document.getElementById('copyBtn');
        btn.textContent = 'Copied!';
        setTimeout(() => {{ btn.textContent = 'Copy Article'; }}, 1500);
      }} catch (e) {{}}
    }});
  </script>
</body>
</html>
"""


def export_article_pages(
    articles: list[Article | dict],
    articles_dir: Path,
    home_href: str = "../index.html",
    page_prefix: str = "",
) -> int:
    """Write a dedicated HTML news page for every article in articles_dir."""
    articles_dir.mkdir(parents=True, exist_ok=True)
    normalized = [_article_to_dict(a) for a in articles]

    # Index by category for fast related-story selection
    by_cat: dict[str, list[dict]] = {}
    for item in normalized:
        by_cat.setdefault(item.get("category", "general"), []).append(item)

    written_files: set[str] = set()
    for idx, item in enumerate(normalized):
        slug = item["slug"]
        filename = f"{slug}.html"
        written_files.add(filename)

        prev_item = normalized[idx - 1] if idx > 0 else None
        next_item = normalized[idx + 1] if idx + 1 < len(normalized) else None
        same_cat: list[dict] = []
        seen_rel = {slug}
        for cand in by_cat.get(item.get("category", "general"), []):
            if cand["slug"] not in seen_rel:
                seen_rel.add(cand["slug"])
                same_cat.append(cand)
                if len(same_cat) >= 4:
                    break
        if len(same_cat) < 4:
            for cand in normalized:
                if cand["slug"] not in seen_rel:
                    seen_rel.add(cand["slug"])
                    same_cat.append(cand)
                    if len(same_cat) >= 4:
                        break

        page_bytes = render_article_page_html(
            item,
            related=same_cat,
            prev_article=prev_item,
            next_article=next_item,
            home_href=home_href,
            page_prefix=page_prefix,
        ).encode("utf-8")
        target_path = articles_dir / filename
        if not target_path.exists() or target_path.read_bytes() != page_bytes:
            target_path.write_bytes(page_bytes)

    # Clean up stale HTML files no longer in the archive/export set
    for existing in articles_dir.glob("*.html"):
        if existing.name not in written_files:
            existing.unlink(missing_ok=True)

    return len(written_files)


def _render_markdown_blocks_to_html(text: str) -> str:
    """Convert lightweight Markdown-formatted article full_text into safe HTML blocks."""
    if not text:
        return ""
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    out: list[str] = []
    list_buf: list[str] = []

    def flush_list() -> None:
        if list_buf:
            out.append("<ul>" + "".join(f"<li>{html.escape(item)}</li>" for item in list_buf) + "</ul>")
            list_buf.clear()

    for block in blocks:
        if block.startswith("- ") or block.startswith("* "):
            for line in block.splitlines():
                stripped = line.lstrip("-* ").strip()
                if stripped:
                    list_buf.append(stripped)
            continue
        flush_list()
        if block.startswith("### "):
            out.append(f"<h4>{html.escape(block[4:].strip())}</h4>")
        elif block.startswith("## "):
            out.append(f"<h3>{html.escape(block[3:].strip())}</h3>")
        elif block.startswith("> "):
            out.append(f"<blockquote>{html.escape(block[2:].strip())}</blockquote>")
        elif block.startswith("```") and block.endswith("```"):
            inner = block[3:-3].strip("\n")
            out.append(f"<pre><code>{html.escape(inner)}</code></pre>")
        else:
            out.append(f"<p>{html.escape(block)}</p>")
    flush_list()
    return "\n".join(out)


def export_markdown(
    articles: list[Article],
    output_path: Path,
    topic: str = "",
    gemini_used: bool = False,
    errors: list[dict] | None = None,
) -> None:
    """Write a detailed Markdown digest of curated blog & news articles."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# The Curated Dispatch — Detailed Feed",
        "",
        f"- **Generated:** {generated_at}",
        f"- **Articles:** {len(articles)} (Text blogs & news only — videos filtered out)",
        f"- **Gemini Curation:** {'Enabled' if gemini_used else 'Offline / Heuristic mode'}",
    ]
    if topic:
        lines.append(f"- **Focus Topic:** {topic}")
    lines.append("")

    for idx, article in enumerate(articles, start=1):
        tags_str = ", ".join(f"`{t}`" for t in article.tags) if article.tags else "`general`"
        words = len((article.full_text or article.summary).split())
        read_mins = max(1, round(words / 220)) if words else 1
        slug = article.slug or article_slug(article.url, article.title)
        page_href = article.page_url or f"articles/{slug}.html"
        lines.append(f"## {idx}. [{article.title}]({page_href})")
        meta = f"**Source:** {article.source_name} | **Category:** {article.category} | **Score:** {article.score} | **Read Time:** ~{read_mins} min | [Original Source]({article.url})"
        if article.author:
            meta += f" | **By:** {article.author}"
        if article.published_at:
            meta += f" | **Published:** {article.published_at}"
        lines.append(meta)
        lines.append(f"**Tags:** {tags_str}")
        if article.curated_reason:
            lines.append(f"**Why it matters:** {article.curated_reason}")
        if article.key_points:
            lines.append("")
            lines.append("**Key Takeaways:**")
            for kp in article.key_points:
                lines.append(f"- {kp}")
        if article.summary:
            lines.append("")
            lines.append(article.summary)
        if article.full_text and len(article.full_text) > len(article.summary) + 40:
            lines.append("")
            lines.append("<details><summary>Full Extracted Dispatch</summary>")
            lines.append("")
            lines.append(article.full_text)
            lines.append("")
            lines.append("</details>")
        lines.append("")

    if errors:
        lines.append("---")
        lines.append("### Source Warnings")
        for err in errors:
            lines.append(f"- **{err['source']}** ({err['url']}): `{err['error']}`")
        lines.append("")

    output_path.write_text("\n".join(lines), encoding="utf-8")


def export_json(articles: list[Article], output_path: Path) -> None:
    """Write curated articles as structured JSON."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = []
    for a in articles:
        d = a.to_dict()
        if not d.get("slug"):
            d["slug"] = article_slug(a.url, a.title)
        if not d.get("page_url"):
            d["page_url"] = f"articles/{d['slug']}.html"
        serialized.append(d)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(serialized),
        "articles": serialized,
    }
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def export_html(
    articles: list[Article],
    output_path: Path,
    topic: str = "",
    gemini_used: bool = False,
) -> None:
    """Write a self-contained static HTML reader page with full inline dispatches."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cards = []
    for a in articles:
        tags_html = "".join(
            f'<span class="tag">{html.escape(t)}</span>' for t in (a.tags or ["general"])
        )
        reason_html = (
            f'<p class="reason"><strong>Why it matters:</strong> {html.escape(a.curated_reason)}</p>'
            if a.curated_reason
            else ""
        )
        kp_html = ""
        if a.key_points:
            kp_items = "".join(f"<li>{html.escape(kp)}</li>" for kp in a.key_points)
            kp_html = f'<div class="takeaways"><strong>Key Takeaways</strong><ul>{kp_items}</ul></div>'
        words = len((a.full_text or a.summary).split())
        read_mins = max(1, round(words / 220)) if words else 1
        byline = f" · By {html.escape(a.author)}" if a.author else ""
        pub = f" · {html.escape(a.published_at)}" if a.published_at else ""
        body_html = _render_markdown_blocks_to_html(a.full_text)
        full_block = (
            f'<details class="full-dispatch"><summary>Read Full Dispatch (~{read_mins} min read)</summary><div class="full-body">{body_html}</div></details>'
            if a.full_text and len(a.full_text) > len(a.summary) + 40
            else ""
        )
        slug = a.slug or article_slug(a.url, a.title)
        page_href = a.page_url or f"articles/{slug}.html"
        cards.append(
            f"""
            <article class="card">
              <div class="meta">{html.escape(a.source_name)} · {html.escape(a.category)}{byline}{pub} · ~{read_mins} min read · Score {a.score}</div>
              <h2><a class="headline-link" href="{html.escape(page_href)}">{html.escape(a.title)}</a></h2>
              {reason_html}
              <p class="summary">{html.escape(a.summary or "No summary available.")}</p>
              {kp_html}
              {full_block}
              <div class="card-foot">
                <div class="tags">{tags_html}</div>
                <div class="card-links">
                  <a class="dedicated-link" href="{html.escape(page_href)}">Dedicated News Page &rarr;</a>
                  <a class="ext-link" href="{html.escape(a.url)}" target="_blank" rel="noopener noreferrer">Source &#8599;</a>
                </div>
              </div>
            </article>
            """
        )

    subtitle = f"Focus: {html.escape(topic)} · " if topic else ""
    mode = "Gemini AI Curated" if gemini_used else "Heuristic Curated"
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>The Curated Dispatch — Detailed Digest</title>
  <style>
    :root {{ color-scheme: dark light; }}
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1rem; line-height: 1.6; background: #0f1419; color: #e6edf3; }}
    header {{ border-bottom: 1px solid #30363d; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
    h1 {{ margin: 0 0 0.4rem; font-size: 1.75rem; font-family: Georgia, serif; }}
    .sub {{ color: #8b949e; font-size: 0.92rem; }}
    .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 1.2rem 1.35rem; margin-bottom: 1.1rem; }}
    .card h2 {{ margin: 0.35rem 0 0.5rem; font-size: 1.2rem; font-family: Georgia, serif; }}
    .headline-link {{ color: inherit; text-decoration: none; }}
    .headline-link:hover {{ color: #58a6ff; text-decoration: underline; }}
    .card-links {{ display: flex; align-items: center; gap: 0.85rem; }}
    .dedicated-link {{ color: #58a6ff; font-size: 0.86rem; font-weight: 600; text-decoration: none; }}
    .dedicated-link:hover {{ text-decoration: underline; }}
    .meta {{ font-size: 0.8rem; color: #8b949e; }}
    .reason {{ font-size: 0.92rem; color: #a5d6ff; margin: 0.35rem 0; }}
    .summary {{ margin: 0.45rem 0 0.7rem; color: #c9d1d9; font-size: 0.96rem; }}
    .takeaways {{ background: #1c222b; border-left: 3px solid #58a6ff; padding: 0.6rem 0.9rem; margin: 0.65rem 0; font-size: 0.9rem; }}
    .takeaways ul {{ margin: 0.35rem 0 0; padding-left: 1.2rem; }}
    .full-dispatch {{ margin: 0.7rem 0; border-top: 1px solid #30363d; padding-top: 0.6rem; }}
    .full-dispatch summary {{ cursor: pointer; color: #58a6ff; font-weight: 600; font-size: 0.9rem; }}
    .full-body {{ margin-top: 0.75rem; font-family: Georgia, serif; color: #e6edf3; font-size: 0.98rem; }}
    .full-body h3, .full-body h4 {{ font-family: system-ui, sans-serif; margin: 1rem 0 0.4rem; }}
    .full-body blockquote {{ border-left: 3px solid #58a6ff; margin: 0.75rem 0; padding: 0.25rem 0.8rem; color: #a5d6ff; }}
    .full-body pre {{ background: #0d1117; padding: 0.75rem; overflow-x: auto; border-radius: 6px; font-size: 0.85rem; }}
    .card-foot {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 0.5rem; margin-top: 0.75rem; }}
    .tags {{ display: flex; flex-wrap: wrap; gap: 0.4rem; }}
    .tag {{ background: #21262d; color: #79c0ff; padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 0.76rem; }}
    .ext-link {{ color: #8b949e; font-size: 0.82rem; text-decoration: none; }}
    .ext-link:hover {{ color: #58a6ff; text-decoration: underline; }}
  </style>
</head>
<body>
  <header>
    <h1>The Curated Dispatch</h1>
    <div class="sub">{subtitle}{len(articles)} articles · {mode} · Inline Full Dispatches · No videos</div>
  </header>
  {''.join(cards) if cards else '<p>No matching articles found.</p>'}
</body>
</html>
"""
    output_path.write_text(page, encoding="utf-8")
