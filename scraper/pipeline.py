"""Shared scraping, deduplication, curation, and export pipeline."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from urllib.parse import quote_plus

import requests

from scraper.fetchers import fetch_all_sources, fetch_article_body_snippet
from scraper.filters import score_article
from scraper.gemini_curator import GeminiCurator
from scraper.models import Article, Source
from scraper.storage import FeedStorage, export_html, export_json, export_markdown

STOP_WORDS = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "from",
    "this",
    "into",
    "after",
    "over",
    "amid",
    "says",
    "news",
}


@dataclass
class ScrapeResult:
    curated_articles: list[Article]
    total_collected: int
    new_added: int
    gemini_used: bool
    errors: list[dict]


def load_config(config_path: Path, sources_url: str = "") -> tuple[list[Source], list[str]]:
    remote_url = (sources_url or os.environ.get("SOURCES_URL", "")).strip()
    if remote_url:
        try:
            resp = requests.get(remote_url, timeout=12)
            resp.raise_for_status()
            data = resp.json()
        except Exception:
            data = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    sources = [Source.from_dict(s) for s in data.get("sources", [])]
    interests = [str(k) for k in data.get("default_interests", [])]
    return sources, interests


def build_dynamic_topic_source(topic: str) -> Source:
    """Create a free Google News RSS query source for an ad-hoc topic."""
    encoded = quote_plus(topic.strip())
    return Source(
        name=f"Topic Search ({topic.strip()})",
        url=f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en",
        source_type="rss",
        category="topic_search",
        enabled=True,
    )


def _title_tokens(title: str) -> set[str]:
    base = title.rsplit(" - ", 1)[0].lower()
    return {t for t in re.findall(r"[a-z0-9]{3,}", base) if t not in STOP_WORDS}


def deduplicate_articles(articles: list[Article], overlap_threshold: float = 0.55) -> list[Article]:
    """Deduplicate articles by URL, exact title, and near-duplicate news headlines."""
    unique: list[Article] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    seen_token_sets: list[set[str]] = []

    for art in articles:
        norm_url = art.url.split("#")[0].rstrip("/")
        norm_title = " ".join(art.title.lower().split())
        if norm_url in seen_urls or norm_title in seen_titles:
            continue

        tokens = _title_tokens(art.title)
        is_near_dup = False
        if len(tokens) >= 4:
            for prev in seen_token_sets:
                min_len = min(len(tokens), len(prev))
                if min_len >= 4 and (len(tokens & prev) / min_len) >= overlap_threshold:
                    is_near_dup = True
                    break
        if is_near_dup:
            continue

        seen_urls.add(norm_url)
        seen_titles.add(norm_title)
        if tokens:
            seen_token_sets.append(tokens)
        unique.append(art)
    return unique


def select_diverse_top(
    articles: list[Article],
    limit: int,
    max_per_source: int = 2,
    max_per_category: int = 5,
) -> list[Article]:
    """Select top-scored articles while balancing both sources and categories."""
    selected: list[Article] = []
    overflow: list[Article] = []
    src_counts: dict[str, int] = {}
    cat_counts: dict[str, int] = {}

    for art in articles:
        if src_counts.get(art.source_name, 0) < max_per_source and cat_counts.get(art.category, 0) < max_per_category:
            selected.append(art)
            src_counts[art.source_name] = src_counts.get(art.source_name, 0) + 1
            cat_counts[art.category] = cat_counts.get(art.category, 0) + 1
            if len(selected) >= limit:
                return selected
        else:
            overflow.append(art)

    for art in overflow:
        if len(selected) >= limit:
            break
        selected.append(art)
    return selected


def run_scrape_cycle(
    config_path: Path,
    db_path: Path,
    output_dir: Path,
    topic: str = "",
    limit: int = 20,
    use_gemini: bool = False,
    discover: bool = False,
    fetch_bodies: bool = False,
    include_seen: bool = True,
    archive_all: bool = True,
) -> ScrapeResult:
    """Execute one full scrape -> filter -> score/curate -> persist -> export cycle."""
    sources, interests = load_config(config_path)
    if topic.strip():
        sources.append(build_dynamic_topic_source(topic))

    curator = GeminiCurator()
    if discover and topic.strip() and curator.available:
        sources.extend(curator.discover_sources(topic))

    raw_articles, errors = fetch_all_sources(sources)
    articles = deduplicate_articles(raw_articles)

    for article in articles:
        score, tags = score_article(article, interests, topic_query=topic)
        article.score = score
        article.tags = tags

    articles.sort(key=lambda a: (a.score, a.published_at), reverse=True)

    storage = FeedStorage(db_path)
    new_added = 0
    if archive_all and articles:
        new_added = storage.upsert_articles(articles)

    candidates = articles if include_seen else (storage.filter_unseen(articles) or articles)

    if fetch_bodies:
        for art in candidates[: min(len(candidates), limit + 10)]:
            if len(art.summary) < 180:
                body = fetch_article_body_snippet(art.url)
                if len(body) > len(art.summary):
                    art.summary = body

    gemini_used = False
    if use_gemini and curator.available:
        curated, gemini_used = curator.curate_articles(
            candidates, interests=interests, topic=topic, limit=limit
        )
    else:
        curated = select_diverse_top(candidates, limit=limit)

    storage.mark_seen(curated)
    if archive_all and gemini_used:
        storage.upsert_articles(curated)
    storage.record_run(
        total_collected=len(articles),
        new_added=new_added,
        gemini_used=gemini_used,
        errors=errors,
    )

    export_markdown(
        curated,
        output_dir / "curated_feed.md",
        topic=topic,
        gemini_used=gemini_used,
        errors=errors,
    )
    export_json(curated, output_dir / "curated_feed.json")
    export_html(
        curated,
        output_dir / "curated_feed.html",
        topic=topic,
        gemini_used=gemini_used,
    )

    # Also write static-host payload (used by GitHub Pages / static CDN reader)
    # Put a balanced multi-topic mix at the top of feed.json so "All Stories" is diverse,
    # while keeping up to 35 items per category so every tab stays full.
    raw_all = storage.query_feed(category="all", limit=180)
    front_urls: set[str] = set()
    frontpage: list[dict] = []
    src_cnt: dict[str, int] = {}
    cat_cnt: dict[str, int] = {}
    for item in raw_all:
        s_name = item.get("source_name", "")
        c_name = item.get("category", "")
        if src_cnt.get(s_name, 0) < 2 and cat_cnt.get(c_name, 0) < 3:
            frontpage.append(item)
            front_urls.add(item["url"])
            src_cnt[s_name] = src_cnt.get(s_name, 0) + 1
            cat_cnt[c_name] = cat_cnt.get(c_name, 0) + 1
            if len(frontpage) >= 27:
                break

    per_cat_pool: list[dict] = list(frontpage)
    seen_feed_urls: set[str] = set(front_urls)
    for cat_key in ("cs_cyber", "world_economy", "movies", "pop_culture", "christianity", "ethiopia", "all"):
        batch = storage.query_feed(category=cat_key, limit=35 if cat_key != "all" else 60)
        for item in batch:
            if item["url"] not in seen_feed_urls:
                seen_feed_urls.add(item["url"])
                per_cat_pool.append(item)
    status_payload = storage.get_status()
    static_feed_path = output_dir / "feed.json"
    static_feed_path.write_text(
        json.dumps(
            {
                "status": status_payload,
                "count": len(per_cat_pool),
                "articles": per_cat_pool,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    return ScrapeResult(
        curated_articles=curated,
        total_collected=len(articles),
        new_added=new_added,
        gemini_used=gemini_used,
        errors=errors,
    )
