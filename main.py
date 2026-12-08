#!/usr/bin/env python3
"""CLI for the free-site blog & news curated feed scraper (with optional Gemini)."""

import argparse
from pathlib import Path
import sys

from scraper.pipeline import (
    deduplicate_articles,
    run_scrape_cycle,
    select_diverse_top,
)

BASE_DIR = Path(__file__).resolve().parent

__all__ = ["deduplicate_articles", "select_diverse_top", "main", "parse_args"]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape free blogs & news sites (no videos) and build a curated feed."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=BASE_DIR / "sources.json",
        help="Path to sources JSON config (default: sources.json)",
    )
    parser.add_argument(
        "--topic",
        type=str,
        default="",
        help='Optional focus topic (e.g. "ethiopia federal police cyberattack shutdown")',
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of curated articles to output (0 = unlimited, default: 0)",
    )
    parser.add_argument(
        "--use-gemini",
        action="store_true",
        help="Use Gemini API (requires GEMINI_API_KEY) for ranking & summaries",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Use Gemini to discover extra free blog/RSS sources for --topic",
    )
    parser.add_argument(
        "--fetch-bodies",
        action="store_true",
        default=True,
        help="Fetch full article pages for detailed in-page reading (default: enabled)",
    )
    parser.add_argument(
        "--no-fetch-bodies",
        action="store_false",
        dest="fetch_bodies",
        help="Disable fetching full article bodies",
    )
    parser.add_argument(
        "--include-seen",
        action="store_true",
        help="Include articles already seen in previous runs",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=BASE_DIR / "output",
        help="Directory for curated_feed.md, .json, and .html",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("[*] Scraping enabled free blog & news sources (videos excluded)...")
    result = run_scrape_cycle(
        config_path=args.config,
        db_path=BASE_DIR / "data" / "feed_cache.db",
        output_dir=args.output_dir,
        topic=args.topic,
        limit=args.limit,
        use_gemini=args.use_gemini,
        discover=args.discover,
        fetch_bodies=args.fetch_bodies,
        include_seen=args.include_seen,
    )

    print(
        f"[*] Collected {result.total_collected} unique non-video articles "
        f"({result.new_added} newly archived, {len(result.errors)} source warnings)."
    )

    print(f"\n=== Top {len(result.curated_articles)} Curated Articles (No Videos) ===")
    for idx, art in enumerate(result.curated_articles, start=1):
        print(f"{idx:2d}. [{art.source_name}] {art.title} (score={art.score})")
        print(f"    {art.url}")

    from server import render_dashboard_html

    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "index.html").write_text(
        render_dashboard_html(static_mode=True), encoding="utf-8"
    )

    print(f"\n[+] Saved Index:    {args.output_dir / 'index.html'}")
    print(f"[+] Saved Markdown: {args.output_dir / 'curated_feed.md'}")
    print(f"[+] Saved HTML:     {args.output_dir / 'curated_feed.html'}")
    print(f"[+] Saved JSON:     {args.output_dir / 'curated_feed.json'}")
    print(f"[+] Dedicated Pages:{args.output_dir / 'articles'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
