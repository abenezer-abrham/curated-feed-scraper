"""Data models for the curated blog and news feed scraper."""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class Source:
    """Represents a free blog, RSS/Atom, JSON, or HTML news source."""

    name: str
    url: str
    source_type: str = "rss"  # rss | atom | html | json_substack | hn_algolia
    category: str = "general"
    enabled: bool = True
    article_selector: Optional[str] = None
    max_pages: int = 1

    @classmethod
    def from_dict(cls, data: dict) -> "Source":
        return cls(
            name=data["name"],
            url=data["url"],
            source_type=data.get("source_type", "rss"),
            category=data.get("category", "general"),
            enabled=data.get("enabled", True),
            article_selector=data.get("article_selector"),
            max_pages=max(1, int(data.get("max_pages", 1))),
        )


@dataclass
class Article:
    """Represents a scraped text blog post or news article."""

    title: str
    url: str
    source_name: str
    category: str
    published_at: str = ""
    summary: str = ""
    full_text: str = ""
    raw_snippet: str = ""
    score: float = 0.0
    tags: list[str] = field(default_factory=list)
    curated_reason: str = ""
    author: str = ""
    image_url: str = ""
    key_points: list[str] = field(default_factory=list)
    slug: str = ""
    page_url: str = ""

    def to_dict(self) -> dict:
        return asdict(self)
