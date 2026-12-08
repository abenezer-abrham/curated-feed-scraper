"""Shared scraping, deduplication, curation, and export pipeline."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from urllib.parse import quote_plus

import requests

from scraper.fetchers import enrich_articles_with_bodies, fetch_all_sources
from scraper.filters import derive_key_points, score_article
from scraper.gemini_curator import GeminiCurator
from scraper.models import Article, Source
from scraper.storage import (
    FeedStorage,
    article_slug,
    export_article_pages,
    export_html,
    export_json,
    export_markdown,
)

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


def order_diverse_feed(articles: list[Article], limit: int = 0) -> list[Article]:
    """Order articles with a diverse multi-topic frontpage first; return all if limit <= 0."""
    if limit > 0:
        return select_diverse_top(articles, limit=limit)
    front = select_diverse_top(articles, limit=min(len(articles), 36), max_per_source=2, max_per_category=5)
    front_urls = {a.url for a in front}
    return front + [a for a in articles if a.url not in front_urls]


def _order_diverse_dicts(items: list[dict]) -> list[dict]:
    """Place a diverse multi-topic frontpage at the top while keeping every archived article."""
    front_urls: set[str] = set()
    frontpage: list[dict] = []
    src_cnt: dict[str, int] = {}
    cat_cnt: dict[str, int] = {}
    for item in items:
        s_name = item.get("source_name", "")
        c_name = item.get("category", "")
        if src_cnt.get(s_name, 0) < 2 and cat_cnt.get(c_name, 0) < 4:
            frontpage.append(item)
            front_urls.add(item["url"])
            src_cnt[s_name] = src_cnt.get(s_name, 0) + 1
            cat_cnt[c_name] = cat_cnt.get(c_name, 0) + 1
            if len(frontpage) >= 36:
                break
    return frontpage + [item for item in items if item["url"] not in front_urls]


def run_scrape_cycle(
    config_path: Path,
    db_path: Path,
    output_dir: Path,
    topic: str = "",
    limit: int = 0,
    use_gemini: bool = False,
    discover: bool = False,
    fetch_bodies: bool = False,
    include_seen: bool = True,
    archive_all: bool = True,
    backfill_thin: bool = True,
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
    redirect_cache = storage.get_url_redirects()
    if redirect_cache:
        for art in articles:
            if art.url in redirect_cache:
                art.url = redirect_cache[art.url]
        articles = deduplicate_articles(articles)

    resolved_map: dict[str, str] = {}
    if fetch_bodies:
        # Enrich ALL unique articles concurrently, reusing SQLite cache for already-fetched URLs
        cached_rich = storage.get_existing_rich_articles(min_full_len=400)
        articles = enrich_articles_with_bodies(
            articles,
            max_fetch=None,
            cached_by_url=cached_rich,
            resolved_map=resolved_map,
        )
        articles = deduplicate_articles(articles)
        for article in articles:
            score, tags = score_article(article, interests, topic_query=topic)
            article.score = score
            article.tags = tags
        articles.sort(key=lambda a: (a.score, a.published_at), reverse=True)
    else:
        for article in articles:
            if not article.key_points:
                article.key_points = derive_key_points(article.title, article.full_text, article.summary)

    new_added = 0
    if archive_all and articles:
        new_added = storage.upsert_articles(articles, mark_body_fetched=fetch_bodies)
        if resolved_map:
            storage.cleanup_resolved_urls(resolved_map)

    if fetch_bodies and archive_all and backfill_thin:
        seen_urls = {a.url for a in articles}
        thin_archived = [
            a for a in storage.get_unfetched_archived_articles(limit=0) if a.url not in seen_urls
        ]
        if thin_archived:
            backfill_resolved: dict[str, str] = {}
            orig_thin_urls = [a.url for a in thin_archived]
            enriched_thin = enrich_articles_with_bodies(
                thin_archived,
                max_fetch=None,
                resolved_map=backfill_resolved,
            )
            kept_urls = {a.url for a in enriched_thin}
            # Remove any archived rows whose Google News target resolved to a video
            video_removed = [u for u in orig_thin_urls if u not in kept_urls and u not in backfill_resolved]
            if video_removed:
                storage.delete_urls(video_removed)
            if enriched_thin:
                for art in enriched_thin:
                    score, tags = score_article(art, interests, topic_query=topic)
                    art.score = max(art.score, score)
                    if not art.tags:
                        art.tags = tags
                storage.upsert_articles(enriched_thin, mark_body_fetched=True)
            if backfill_resolved:
                storage.cleanup_resolved_urls(backfill_resolved)

    candidates = articles if include_seen else (storage.filter_unseen(articles) or articles)

    gemini_used = False
    if use_gemini and curator.available:
        gemini_limit = limit if limit > 0 else min(len(candidates), 40)
        curated, gemini_used = curator.curate_articles(
            candidates, interests=interests, topic=topic, limit=gemini_limit
        )
        if limit <= 0 and gemini_used:
            curated_urls = {a.url for a in curated}
            curated.extend(a for a in candidates if a.url not in curated_urls)
    else:
        curated = order_diverse_feed(candidates, limit=limit)

    for art in curated:
        if not art.slug:
            art.slug = article_slug(art.url, art.title)
        if not art.page_url:
            art.page_url = f"articles/{art.slug}.html"

    storage.mark_seen(curated)
    if archive_all and gemini_used:
        storage.upsert_articles(curated, mark_body_fetched=fetch_bodies)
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

    # Query ALL archived articles (unlimited) and generate a dedicated HTML news page for every link
    raw_all = storage.query_feed(category="all", limit=None) if archive_all else []
    if not raw_all:
        raw_all = [
            {
                **art.to_dict(),
                "slug": art.slug or article_slug(art.url, art.title),
                "page_url": art.page_url or f"articles/{article_slug(art.url, art.title)}.html",
                "word_count": len((art.full_text or art.summary).split()),
                "read_minutes": max(1, round(len((art.full_text or art.summary).split()) / 220)),
            }
            for art in curated
        ]

    ordered_all = _order_diverse_dicts(raw_all)
    export_article_pages(
        ordered_all,
        output_dir / "articles",
        home_href="../index.html",
        page_prefix="",
    )

    # Keep feed.json fast & compact by keeping full_text inline only for top frontpage stories
    # while every story links to its full dedicated articles/<slug>.html page.
    feed_payload_items: list[dict] = []
    for idx, item in enumerate(ordered_all):
        entry = dict(item)
        if idx >= 60 and len(ordered_all) > 120:
            entry["full_text"] = ""
        feed_payload_items.append(entry)

    status_payload = storage.get_status()
    static_feed_path = output_dir / "feed.json"
    static_feed_path.write_text(
        json.dumps(
            {
                "status": status_payload,
                "count": len(feed_payload_items),
                "articles": feed_payload_items,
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
