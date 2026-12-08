#!/usr/bin/env python3
"""Build a static WSJ-style site in docs/ for 24/7 cloud hosting (e.g. GitHub Pages)."""

import argparse
from pathlib import Path
import sys

from scraper.gemini_curator import GeminiCurator
from scraper.pipeline import run_scrape_cycle
from server import render_dashboard_html

BASE_DIR = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build static docs/ feed site for cloud hosting.")
    parser.add_argument("--docs-dir", type=Path, default=BASE_DIR / "docs")
    parser.add_argument("--topic", default="")
    parser.add_argument("--limit", type=int, default=0, help="Max curated digest items (0 = unlimited)")
    args = parser.parse_args(argv)

    args.docs_dir.mkdir(parents=True, exist_ok=True)
    use_gemini = GeminiCurator().available

    result = run_scrape_cycle(
        config_path=BASE_DIR / "sources.json",
        db_path=BASE_DIR / "data" / "feed_cache.db",
        output_dir=args.docs_dir,
        topic=args.topic,
        limit=args.limit,
        use_gemini=use_gemini,
        fetch_bodies=True,
        include_seen=True,
        archive_all=True,
    )
    (args.docs_dir / "index.html").write_text(
        render_dashboard_html(static_mode=True), encoding="utf-8"
    )
    print(
        f"[+] Built static cloud site in {args.docs_dir} "
        f"({result.total_collected} unique articles, {result.new_added} newly archived)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
