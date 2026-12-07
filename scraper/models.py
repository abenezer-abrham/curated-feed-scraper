"""Data models for the curated blog and news feed scraper."""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class Source:
    """Represents a free blog, RSS/Atom, JSON, or HTML news source."""

    name: str
    url: str
    source_type: str = "rss"  # rss | atom | html | hn_algolia
    category: str = "general"
    enabled: bool = True
    article_selector: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "Source":
        return cls(
            name=data["name"],
            url=data["url"],
            source_type=data.get("source_type", "rss"),
            category=data.get("category", "general"),
            enabled=data.get("enabled", True),
            article_selector=data.get("article_selector"),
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
    raw_snippet: str = ""
    score: float = 0.0
    tags: list[str] = field(default_factory=list)
    curated_reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)
