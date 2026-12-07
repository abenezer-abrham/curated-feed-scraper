"""SQLite deduplication/archive store and Markdown/HTML/JSON feed exporters."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import html
import json
from pathlib import Path
import sqlite3
from typing import Optional

from scraper.models import Article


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
                    score REAL NOT NULL DEFAULT 0.0,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    curated_reason TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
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

    def upsert_articles(self, articles: list[Article]) -> int:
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
                conn.execute(
                    """
                    INSERT INTO articles (
                        url_hash, url, title, source_name, category, published_at,
                        summary, score, tags_json, curated_reason, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(url_hash) DO UPDATE SET
                        title = excluded.title,
                        published_at = CASE WHEN excluded.published_at != '' THEN excluded.published_at ELSE articles.published_at END,
                        summary = CASE WHEN length(excluded.summary) > length(articles.summary) THEN excluded.summary ELSE articles.summary END,
                        score = MAX(articles.score, excluded.score),
                        tags_json = CASE WHEN excluded.tags_json != '[]' THEN excluded.tags_json ELSE articles.tags_json END,
                        curated_reason = CASE WHEN excluded.curated_reason != '' THEN excluded.curated_reason ELSE articles.curated_reason END,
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
                        float(art.score),
                        json.dumps(art.tags, ensure_ascii=False),
                        art.curated_reason,
                        now_iso,
                        now_iso,
                    ),
                )
            return new_count

    def query_feed(
        self,
        category: Optional[str] = None,
        query: str = "",
        limit: int = 60,
    ) -> list[dict]:
        """Query the persistent curated feed ordered by recency & relevance score."""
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
            clauses.append("(title LIKE ? OR summary LIKE ? OR source_name LIKE ? OR tags_json LIKE ?)")
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT url, title, source_name, category, published_at, summary, score,
                   tags_json, curated_reason, first_seen_at, last_seen_at
            FROM articles
            {where_sql}
            ORDER BY substr(published_at, 1, 10) DESC, score DESC, last_seen_at DESC
            LIMIT ?
        """
        params.append(max(1, min(limit, 250)))

        with self._connect(row_factory=sqlite3.Row) as conn:
            rows = conn.execute(sql, params).fetchall()

        results: list[dict] = []
        for row in rows:
            results.append(
                {
                    "url": row["url"],
                    "title": row["title"],
                    "source_name": row["source_name"],
                    "category": row["category"],
                    "published_at": row["published_at"],
                    "summary": row["summary"],
                    "score": row["score"],
                    "tags": json.loads(row["tags_json"] or "[]"),
                    "curated_reason": row["curated_reason"],
                    "first_seen_at": row["first_seen_at"],
                    "last_seen_at": row["last_seen_at"],
                }
            )
        return results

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


def export_markdown(
    articles: list[Article],
    output_path: Path,
    topic: str = "",
    gemini_used: bool = False,
    errors: list[dict] | None = None,
) -> None:
    """Write a clean Markdown digest of curated blog & news articles."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# Curated Blog & News Feed",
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
        lines.append(f"## {idx}. [{article.title}]({article.url})")
        meta = f"**Source:** {article.source_name} | **Category:** {article.category} | **Score:** {article.score}"
        if article.published_at:
            meta += f" | **Published:** {article.published_at}"
        lines.append(meta)
        lines.append(f"**Tags:** {tags_str}")
        if article.curated_reason:
            lines.append(f"**Why it's interesting:** {article.curated_reason}")
        if article.summary:
            lines.append("")
            lines.append(article.summary)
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
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(articles),
        "articles": [a.to_dict() for a in articles],
    }
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def export_html(
    articles: list[Article],
    output_path: Path,
    topic: str = "",
    gemini_used: bool = False,
) -> None:
    """Write a self-contained static HTML reader page for the curated feed."""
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
        pub = f" · {html.escape(a.published_at)}" if a.published_at else ""
        cards.append(
            f"""
            <article class="card">
              <div class="meta">{html.escape(a.source_name)} · {html.escape(a.category)}{pub} · Score {a.score}</div>
              <h2><a href="{html.escape(a.url)}" target="_blank" rel="noopener noreferrer">{html.escape(a.title)}</a></h2>
              {reason_html}
              <p class="summary">{html.escape(a.summary or "No summary available.")}</p>
              <div class="tags">{tags_html}</div>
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
  <title>Curated Blog & News Feed</title>
  <style>
    :root {{ color-scheme: dark light; }}
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 880px; margin: 2rem auto; padding: 0 1rem; line-height: 1.55; background: #0f1419; color: #e6edf3; }}
    header {{ border-bottom: 1px solid #30363d; padding-bottom: 1rem; margin-bottom: 1.5rem; }}
    h1 {{ margin: 0 0 0.4rem; font-size: 1.7rem; }}
    .sub {{ color: #8b949e; font-size: 0.92rem; }}
    .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 1.1rem 1.25rem; margin-bottom: 1rem; }}
    .card h2 {{ margin: 0.35rem 0 0.5rem; font-size: 1.15rem; }}
    .card a {{ color: #58a6ff; text-decoration: none; }}
    .card a:hover {{ text-decoration: underline; }}
    .meta {{ font-size: 0.82rem; color: #8b949e; }}
    .reason {{ font-size: 0.9rem; color: #a5d6ff; margin: 0.35rem 0; }}
    .summary {{ margin: 0.4rem 0 0.7rem; color: #c9d1d9; font-size: 0.95rem; }}
    .tags {{ display: flex; flex-wrap: wrap; gap: 0.4rem; }}
    .tag {{ background: #21262d; color: #79c0ff; padding: 0.15rem 0.55rem; border-radius: 999px; font-size: 0.76rem; }}
  </style>
</head>
<body>
  <header>
    <h1>Curated Blog &amp; News Feed</h1>
    <div class="sub">{subtitle}{len(articles)} articles · {mode} · No videos</div>
  </header>
  {''.join(cards) if cards else '<p>No matching articles found.</p>'}
</body>
</html>
"""
    output_path.write_text(page, encoding="utf-8")
