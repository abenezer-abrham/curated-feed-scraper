"""Filtering, video-exclusion, text extraction, and heuristic scoring."""

from datetime import datetime
import re
from typing import Optional
from urllib.parse import urlparse
from bs4 import BeautifulSoup
from scraper.models import Article

VIDEO_DOMAINS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "vimeo.com",
    "player.vimeo.com",
    "tiktok.com",
    "www.tiktok.com",
    "vm.tiktok.com",
    "twitch.tv",
    "www.twitch.tv",
    "dailymotion.com",
    "www.dailymotion.com",
    "rumble.com",
    "odysee.com",
    "bitchute.com",
    "loom.com",
    "www.loom.com",
}

VIDEO_PATH_PREFIXES = (
    "/watch",
    "/shorts/",
    "/reel/",
    "/reels/",
    "/video/",
    "/videos/",
    "/live/",
    "/clip/",
)

VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv", ".flv")

SOCIAL_POST_DOMAINS = {
    "facebook.com",
    "www.facebook.com",
    "m.facebook.com",
    "instagram.com",
    "www.instagram.com",
    "x.com",
    "twitter.com",
    "www.twitter.com",
}

SOCIAL_TITLE_SUFFIXES = (
    " - facebook",
    " - instagram",
    " - tiktok",
    " - youtube",
    " - x",
    " | facebook",
)

VIDEO_TITLE_PATTERNS = [
    re.compile(r"^\s*\[video\]", re.IGNORECASE),
    re.compile(r"^\s*video\s*:", re.IGNORECASE),
    re.compile(r"\(video\)\s*$", re.IGNORECASE),
    re.compile(r"\bwatch\s+now\b", re.IGNORECASE),
    re.compile(r"\bwatch\s+the\s+(official\s+)?(teaser\s+)?trailer\b", re.IGNORECASE),
    re.compile(r"\byoutube\s+(video|channel|livestream)\b", re.IGNORECASE),
]

PROMO_OR_NOISE_PATTERNS = [
    re.compile(r"\bsponsored\b", re.IGNORECASE),
    re.compile(r"\bwebinar\b", re.IGNORECASE),
    re.compile(r"\bpodcast\s+episode\b", re.IGNORECASE),
    re.compile(r"\bpromo\s+code\b", re.IGNORECASE),
]


BOILERPLATE_SUBSTRINGS = (
    "posts from this topic will be added to your daily email",
    "sign up for our newsletter",
    "subscribe to our newsletter",
    "subscribe now",
    "get the latest news",
    "follow us on",
    "click here if you are not redirected",
    "advertisement",
    "all rights reserved",
    "enable javascript to view",
    "cookie policy",
    "accept all cookies",
)


def is_boilerplate_text(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low:
        return True
    return any(marker in low for marker in BOILERPLATE_SUBSTRINGS)


def clean_html_text(
    raw_html: str,
    max_chars: Optional[int] = 600,
    preserve_paragraphs: bool = False,
) -> str:
    """Strip HTML tags and collapse whitespace into clean readable text."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    if preserve_paragraphs:
        blocks: list[str] = []
        seen: set[str] = set()
        for el in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre", "figcaption"]):
            if el.name == "p" and el.find_parent(["li", "blockquote"]):
                continue
            if el.name == "pre":
                raw_pre = "\n".join(line.rstrip() for line in el.get_text().splitlines() if line.strip())
                if len(raw_pre) > 15 and raw_pre not in seen:
                    seen.add(raw_pre)
                    blocks.append(f"```\n{raw_pre}\n```")
                continue
            txt = " ".join(el.get_text(" ", strip=True).split())
            min_len = 8 if el.name in {"h1", "h2", "h3", "h4"} else 20
            if len(txt) < min_len or is_boilerplate_text(txt) or txt in seen:
                continue
            seen.add(txt)
            if el.name in {"h1", "h2"}:
                blocks.append(f"## {txt}")
            elif el.name in {"h3", "h4"}:
                blocks.append(f"### {txt}")
            elif el.name == "blockquote":
                blocks.append(f"> {txt}")
            elif el.name == "li":
                blocks.append(f"- {txt}")
            else:
                blocks.append(txt)
        text = "\n\n".join(blocks) if blocks else " ".join(soup.get_text(" ", strip=True).split())
    else:
        text = " ".join(soup.get_text(" ", strip=True).split())
    if max_chars is not None and max_chars > 0 and len(text) > max_chars:
        return text[: max_chars - 3].rstrip() + "..."
    return text


def derive_key_points(title: str, full_text: str, summary: str, max_points: int = 3) -> list[str]:
    """Extract concise, high-signal takeaway sentences from article body or summary."""
    source_text = (full_text or "").strip() or (summary or "").strip()
    if not source_text:
        return []

    title_words = {w for w in re.findall(r"[a-z0-9]{4,}", (title or "").lower())}
    candidates: list[str] = []
    for block in source_text.split("\n\n"):
        b = block.strip()
        if not b or b.startswith("```"):
            continue
        if b.startswith("## ") or b.startswith("### "):
            continue
        if b.startswith("- "):
            item = b[2:].strip()
            if 35 <= len(item) <= 220 and not is_boilerplate_text(item):
                candidates.append(item)
            continue
        if b.startswith("> "):
            b = b[2:].strip()
        for sent in re.split(r"(?<=[.!?])\s+", b):
            s = sent.strip()
            if 45 <= len(s) <= 240 and not is_boilerplate_text(s):
                candidates.append(s)

    scored: list[tuple[float, int, str]] = []
    seen_norm: set[str] = set()
    for idx, sent in enumerate(candidates[:60]):
        norm = sent.lower()
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        s_words = {w for w in re.findall(r"[a-z0-9]{4,}", norm)}
        if title_words and s_words:
            overlap = len(title_words & s_words) / max(1, len(title_words))
            if overlap > 0.75 and idx == 0:
                continue
        score = 1.0
        if re.search(r"\d", sent):
            score += 1.2
        if any(tok in norm for tok in ("because", "however", "announced", "released", "discovered", "according", "million", "billion", "percent", "%", "cve-")):
            score += 1.0
        if idx < 4:
            score += 0.5
        scored.append((score, idx, sent))

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = sorted(scored[:max_points], key=lambda item: item[1])
    return [item[2] for item in chosen]


def is_video_content(url: str, title: str = "", raw_html: str = "") -> bool:
    """Return True if the item is primarily a video link, embed, or video post."""
    if not url:
        return True

    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()

    if host in VIDEO_DOMAINS or any(host.endswith("." + d) for d in VIDEO_DOMAINS):
        return True

    if any(path.endswith(ext) for ext in VIDEO_EXTENSIONS):
        return True

    if any(path.startswith(prefix) for prefix in VIDEO_PATH_PREFIXES):
        return True

    if host in SOCIAL_POST_DOMAINS or any(host.endswith("." + d) for d in SOCIAL_POST_DOMAINS):
        return True

    title_lower = (title or "").strip().lower()
    if any(title_lower.endswith(suffix) for suffix in SOCIAL_TITLE_SUFFIXES):
        return True

    # Facebook Watch / Instagram Reels / X video URLs
    if ("instagram.com" in host and "/reel" in path) or (
        "facebook.com" in host and ("/watch" in path or "/videos" in path)
    ):
        return True

    for pattern in VIDEO_TITLE_PATTERNS:
        if pattern.search(title or ""):
            return True

    # Detect embedded video-only RSS posts (e.g. YouTube iframe with almost no text)
    if raw_html and "<" in raw_html:
        soup = BeautifulSoup(raw_html, "lxml")
        has_video_tag = bool(soup.find("video"))
        video_iframe = any(
            any(dom in (iframe.get("src") or "").lower() for dom in ("youtube", "youtu.be", "vimeo", "tiktok", "dailymotion"))
            for iframe in soup.find_all("iframe")
        )
        plain_len = len(clean_html_text(raw_html, max_chars=2000))
        if (has_video_tag or video_iframe) and plain_len < 160:
            return True

    return False


def score_article(article: Article, keywords: list[str], topic_query: str = "") -> tuple[float, list[str]]:
    """Score an article based on keyword matches, topic focus, and content depth."""
    haystack = f"{article.title} {article.summary} {article.raw_snippet} {article.category}".lower()
    score = 1.0
    matched_tags: list[str] = []

    # High-signal topic keywords
    for kw in keywords:
        kw_l = kw.strip().lower()
        if not kw_l:
            continue
        if kw_l in article.title.lower():
            score += 3.0
            matched_tags.append(kw_l)
        elif kw_l in haystack:
            score += 1.5
            matched_tags.append(kw_l)

    # Extra boost for explicit user topic terms
    if topic_query:
        for term in re.findall(r"[a-zA-Z0-9_-]{3,}", topic_query.lower()):
            if term in article.title.lower():
                score += 4.0
                if term not in matched_tags:
                    matched_tags.append(term)
            elif term in haystack:
                score += 2.0
                if term not in matched_tags:
                    matched_tags.append(term)

    # Category priority across curated pillars
    if article.category in {
        "cybersecurity",
        "ethiopia_cyber",
        "investigative",
        "ethiopia_news",
        "cs_tech",
        "world_economy",
        "pop_culture",
        "movies",
        "christianity",
    }:
        score += 1.5

    # Reward real article summaries and full dispatches over bare links
    if len(article.summary) >= 120:
        score += 1.0
    if len(article.full_text) >= 600:
        score += 0.75

    # Prefer fresh news/blogs over multi-year-old search matches
    if article.published_at:
        try:
            pub_dt = datetime.strptime(article.published_at[:10], "%Y-%m-%d")
            age_days = (datetime.now() - pub_dt).days
            if age_days <= 14:
                score += 2.0
            elif age_days <= 60:
                score += 0.8
            elif age_days > 180:
                score -= 2.5
        except ValueError:
            pass

    # Down-rank promotional noise
    for pattern in PROMO_OR_NOISE_PATTERNS:
        if pattern.search(haystack):
            score -= 2.5

    # Deduplicate tags preserving order
    unique_tags = list(dict.fromkeys(matched_tags))[:6]
    return round(score, 2), unique_tags
