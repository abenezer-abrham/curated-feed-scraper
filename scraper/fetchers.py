"""Fetchers for free RSS, Atom, HTML blog indexes, and JSON endpoints."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
import html
import logging
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

from scraper.filters import clean_html_text, is_video_content
from scraper.models import Article, Source

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/html, application/json;q=0.9, */*;q=0.8",
}


def _normalize_date(raw_date: str) -> str:
    if not raw_date:
        return ""
    raw_date = raw_date.strip()
    try:
        dt = parsedate_to_datetime(raw_date)
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return raw_date[:19].replace("T", " ")


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for child in elem:
        if _local_name(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def parse_rss_or_atom(xml_text: str, source: Source) -> list[Article]:
    """Parse RSS 2.0, RDF, or Atom XML into non-video Article objects."""
    articles: list[Article] = []
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError as exc:
        logger.warning("XML parse failed for %s: %s", source.name, exc)
        return articles

    root_name = _local_name(root.tag)
    entries = []
    if root_name == "feed":
        entries = [el for el in root if _local_name(el.tag) == "entry"]
    else:
        channel = next((el for el in root if _local_name(el.tag) == "channel"), root)
        entries = [el for el in channel if _local_name(el.tag) in {"item", "entry"}]

    for entry in entries:
        title = html.unescape(_child_text(entry, ("title",)))
        link = _child_text(entry, ("link",))
        if not link:
            for child in entry:
                if _local_name(child.tag) == "link":
                    rel = child.attrib.get("rel", "alternate")
                    href = child.attrib.get("href", "")
                    if href and rel in ("alternate", ""):
                        link = href.strip()
                        break
        if not link:
            link = _child_text(entry, ("id", "guid"))

        raw_desc = _child_text(entry, ("encoded", "content", "description", "summary"))
        pub_date = _normalize_date(
            _child_text(entry, ("pubdate", "published", "updated", "date"))
        )

        if not title or not link.startswith("http"):
            continue
        if is_video_content(link, title=title, raw_html=raw_desc):
            continue

        cleaned_summary = clean_html_text(raw_desc, max_chars=450)
        articles.append(
            Article(
                title=" ".join(title.split()),
                url=link,
                source_name=source.name,
                category=source.category,
                published_at=pub_date,
                summary=cleaned_summary,
                raw_snippet=cleaned_summary,
            )
        )
    return articles


def parse_html_blog(html_text: str, source: Source) -> list[Article]:
    """Extract blog posts/articles from a generic HTML blog index page."""
    soup = BeautifulSoup(html_text, "lxml")
    articles: list[Article] = []
    seen_urls: set[str] = set()

    candidates = []
    if source.article_selector:
        candidates = soup.select(source.article_selector)
    else:
        candidates = soup.select("article, .post, .blog-post, main h2 a, main h3 a, h2 a, h3 a")

    for node in candidates:
        link_tag = node if node.name == "a" else node.find("a", href=True)
        if not link_tag or not link_tag.get("href"):
            continue
        full_url = urljoin(source.url, link_tag["href"].strip())
        if not full_url.startswith("http") or full_url in seen_urls:
            continue

        heading = node.find(["h1", "h2", "h3", "h4"]) if node.name != "a" else link_tag
        title = " ".join((heading or link_tag).get_text(" ", strip=True).split())
        if len(title) < 12:
            continue

        snippet_tag = node.find("p") if node.name != "a" else None
        snippet = clean_html_text(str(snippet_tag), max_chars=350) if snippet_tag else ""

        if is_video_content(full_url, title=title, raw_html=str(node)):
            continue

        seen_urls.add(full_url)
        articles.append(
            Article(
                title=title,
                url=full_url,
                source_name=source.name,
                category=source.category,
                published_at="",
                summary=snippet,
                raw_snippet=snippet,
            )
        )
        if len(articles) >= 25:
            break

    return articles


def fetch_article_body_snippet(url: str, timeout: int = 8) -> str:
    """Fetch a webpage and extract leading article paragraphs for deeper context."""
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
        if resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
            return ""
        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup.body
        if not container:
            return ""
        paragraphs = [
            " ".join(p.get_text(" ", strip=True).split())
            for p in container.find_all("p")
        ]
        substantive = [p for p in paragraphs if len(p) > 45][:4]
        combined = " ".join(substantive)
        return combined[:650] + ("..." if len(combined) > 650 else "")
    except Exception:
        return ""


def fetch_source(source: Source, timeout: int = 12) -> tuple[Source, list[Article], str]:
    """Fetch and parse a single source safely. Returns (source, articles, error)."""
    if not source.enabled:
        return source, [], ""
    try:
        resp = requests.get(source.url, headers=DEFAULT_HEADERS, timeout=timeout)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "").lower()

        if source.source_type in {"rss", "atom"} or "xml" in content_type or resp.text.lstrip().startswith("<"):
            if source.source_type == "html" and not resp.text.lstrip().startswith("<?xml"):
                return source, parse_html_blog(resp.text, source), ""
            parsed = parse_rss_or_atom(resp.text, source)
            if not parsed and source.source_type == "html":
                parsed = parse_html_blog(resp.text, source)
            return source, parsed, ""

        return source, parse_html_blog(resp.text, source), ""
    except Exception as exc:
        return source, [], str(exc)


def fetch_all_sources(
    sources: list[Source], max_workers: int = 8, timeout: int = 12
) -> tuple[list[Article], list[dict]]:
    """Fetch all enabled sources concurrently and return (articles, errors)."""
    all_articles: list[Article] = []
    errors: list[dict] = []
    enabled = [s for s in sources if s.enabled]

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(fetch_source, src, timeout): src for src in enabled}
        for future in as_completed(futures):
            src, articles, err = future.result()
            if err:
                errors.append({"source": src.name, "url": src.url, "error": err})
            else:
                all_articles.extend(articles)

    return all_articles, errors
