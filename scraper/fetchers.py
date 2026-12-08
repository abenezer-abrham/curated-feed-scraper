"""Fetchers for free RSS, Atom, HTML blog indexes, and JSON endpoints."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import html
import json
import logging
import re
import threading
from typing import Optional
from urllib.parse import quote, urljoin, urlparse
import warnings
import xml.etree.ElementTree as ET

import requests
from requests.adapters import HTTPAdapter
import urllib3
from bs4 import BeautifulSoup

from scraper.filters import (
    clean_html_text,
    derive_key_points,
    is_boilerplate_text,
    is_video_content,
)
from scraper.models import Article, Source

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/html, application/json;q=0.9, */*;q=0.8",
}

_THREAD_LOCAL = threading.local()
_HOST_LOCKS_GUARD = threading.Lock()
_HOST_SEMAPHORES: dict[str, threading.BoundedSemaphore] = {}


def _get_session() -> requests.Session:
    """Return a per-thread pooled requests.Session for efficient keep-alive reuse."""
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        sess.headers.update(DEFAULT_HEADERS)
        _THREAD_LOCAL.session = sess
    return sess


@contextmanager
def _host_slot(url: str, max_per_host: int = 4):
    """Limit concurrent requests per domain to avoid rate-limits while maximizing cross-host parallelism."""
    host = (urlparse(url).netloc or "").lower()
    if not host:
        yield
        return
    with _HOST_LOCKS_GUARD:
        sem = _HOST_SEMAPHORES.get(host)
        if sem is None:
            sem = threading.BoundedSemaphore(max_per_host)
            _HOST_SEMAPHORES[host] = sem
    with sem:
        yield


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
    for target in names:
        for child in elem:
            if _local_name(child.tag) == target:
                txt = (child.text or "").strip()
                if not txt:
                    txt = "".join(child.itertext()).strip()
                if txt:
                    return txt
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

        raw_content = _child_text(entry, ("encoded", "content"))
        raw_summary = _child_text(entry, ("description", "summary"))
        raw_rich = raw_content if len(raw_content) >= len(raw_summary) else raw_summary
        raw_desc = raw_summary or raw_content
        pub_date = _normalize_date(
            _child_text(entry, ("pubdate", "published", "updated", "date"))
        )
        author = html.unescape(_child_text(entry, ("creator", "author")))
        if not author:
            for child in entry:
                if _local_name(child.tag) == "author":
                    name_txt = _child_text(child, ("name",))
                    if name_txt:
                        author = html.unescape(name_txt)
                        break

        image_url = ""
        for child in entry:
            lname = _local_name(child.tag)
            if lname in {"thumbnail", "content"} and child.attrib.get("url", "").startswith("http"):
                med_type = child.attrib.get("type", "").lower()
                if not med_type or med_type.startswith("image/"):
                    image_url = child.attrib["url"].strip()
                    break
            if lname == "enclosure" and child.attrib.get("type", "").lower().startswith("image/"):
                enc_url = child.attrib.get("url", "").strip()
                if enc_url.startswith("http"):
                    image_url = enc_url
                    break

        if not title or not link.startswith("http"):
            continue
        if is_video_content(link, title=title, raw_html=raw_rich):
            continue

        # For hnrss.org items, extract the real article URL & clean up metadata boilerplate
        hn_match = re.search(r"Article URL:\s*(https?://\S+)", clean_html_text(raw_desc, max_chars=800))
        if hn_match and "news.ycombinator.com" in link:
            candidate_url = hn_match.group(1).rstrip(".,)")
            if not is_video_content(candidate_url, title=title):
                link = candidate_url
            raw_desc = ""
            raw_rich = ""

        full_from_feed = clean_html_text(raw_rich, max_chars=None, preserve_paragraphs=True)
        cleaned_summary = clean_html_text(raw_desc, max_chars=380)
        if len(cleaned_summary) < 80 and full_from_feed:
            prose = " ".join(
                b for b in full_from_feed.split("\n\n") if not b.startswith(("#", ">", "-", "```"))
            )
            prose = " ".join((prose or full_from_feed).split())
            if len(prose) > len(cleaned_summary):
                cleaned_summary = prose[:377].rstrip() + ("..." if len(prose) > 377 else "")
        articles.append(
            Article(
                title=" ".join(title.split()),
                url=link,
                source_name=source.name,
                category=source.category,
                published_at=pub_date,
                summary=cleaned_summary,
                full_text=(
                    full_from_feed
                    if full_from_feed and (len(full_from_feed) > len(cleaned_summary) or "\n\n" in full_from_feed)
                    else ""
                ),
                raw_snippet=cleaned_summary,
                author=" ".join(author.split())[:120],
                image_url=image_url,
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

    return articles


def resolve_google_news_url(url: str, timeout: int = 8) -> str:
    """Resolve a news.google.com RSS redirect URL to its canonical publisher URL."""
    if "news.google.com" not in url:
        return url
    sess = _get_session()
    try:
        with _host_slot(url, max_per_host=12):
            resp = sess.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return url
        if "news.google.com" not in resp.url and resp.url.startswith("http"):
            return resp.url
        sg = ""
        ts = ""
        m_sg = re.search(r'data-n-a-sg="([^"]+)"', resp.text)
        m_ts = re.search(r'data-n-a-ts="([^"]+)"', resp.text)
        if m_sg and m_ts:
            sg, ts = m_sg.group(1), m_ts.group(1)
        else:
            soup = BeautifulSoup(resp.text, "lxml")
            cw = soup.select_one("c-wiz > div[jscontroller]") or soup.select_one("[data-n-a-sg][data-n-a-ts]")
            if cw:
                sg = cw.get("data-n-a-sg") or ""
                ts = cw.get("data-n-a-ts") or ""
        if not sg or not ts:
            return url
        art_id = url.split("/articles/")[-1].split("?")[0]
        if not art_id:
            return url
        req_inner = json.dumps(
            [
                "garturlreq",
                [
                    ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
                    "X",
                    "X",
                    1,
                    [1, 1, 1],
                    1,
                    1,
                    None,
                    0,
                    0,
                    None,
                    0,
                ],
                art_id,
                int(ts) if str(ts).isdigit() else ts,
                sg,
            ]
        )
        with _host_slot("https://news.google.com", max_per_host=12):
            batch_resp = sess.post(
                "https://news.google.com/_/DotsSplashUi/data/batchexecute",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "User-Agent": DEFAULT_HEADERS["User-Agent"],
                },
                data="f.req=" + quote(json.dumps([[["Fbv4je", req_inner]]])),
                timeout=timeout,
            )
        if batch_resp.status_code != 200:
            return url
        for line in batch_resp.text.splitlines():
            if "garturlres" in line:
                arr = json.loads(line)
                inner = json.loads(arr[0][2])
                if len(inner) > 1 and isinstance(inner[1], str) and inner[1].startswith("http"):
                    return inner[1]
    except Exception:
        pass
    return url


def _extract_json_ld_details(soup: BeautifulSoup) -> tuple[str, str, str]:
    """Extract (articleBody, author, image_url) from JSON-LD scripts if present."""
    body = ""
    author = ""
    image = ""
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        items = payload if isinstance(payload, list) else [payload]
        expanded: list[dict] = []
        for item in items:
            if isinstance(item, dict):
                if isinstance(item.get("@graph"), list):
                    expanded.extend(g for g in item["@graph"] if isinstance(g, dict))
                else:
                    expanded.append(item)
        for obj in expanded:
            if not body and isinstance(obj.get("articleBody"), str):
                body = obj["articleBody"].strip()
            if not author and obj.get("author"):
                auth_val = obj["author"]
                if isinstance(auth_val, dict) and auth_val.get("name"):
                    author = str(auth_val["name"]).strip()
                elif isinstance(auth_val, list) and auth_val and isinstance(auth_val[0], dict):
                    author = str(auth_val[0].get("name", "")).strip()
                elif isinstance(auth_val, str):
                    author = auth_val.strip()
            if not image and obj.get("image"):
                img_val = obj["image"]
                if isinstance(img_val, str) and img_val.startswith("http"):
                    image = img_val.strip()
                elif isinstance(img_val, dict) and str(img_val.get("url", "")).startswith("http"):
                    image = str(img_val["url"]).strip()
                elif isinstance(img_val, list) and img_val:
                    first_img = img_val[0]
                    if isinstance(first_img, str) and first_img.startswith("http"):
                        image = first_img.strip()
                    elif isinstance(first_img, dict) and str(first_img.get("url", "")).startswith("http"):
                        image = str(first_img["url"]).strip()
    return body, author, image


def _is_protected_article_container(tag) -> bool:
    """Avoid pruning elements that wrap the primary article body (e.g. Substack newsletter-post)."""
    if getattr(tag, "name", None) in {"html", "body", "main", "article"}:
        return True
    if tag.get("role") == "main":
        return True
    if tag.select_one(
        ".body.markup, .available-content, .entry-content, .post-content, .article-content, "
        '[itemprop="articleBody"], article, main'
    ):
        return True
    return len(tag.find_all("p")) >= 4


def _format_plain_paragraphs(raw: str) -> str:
    """Normalize plain-text articleBody into readable paragraphs without losing existing breaks."""
    cleaned = html.unescape((raw or "").strip())
    if not cleaned:
        return ""
    if "\n\n" in cleaned:
        paras = [" ".join(p.split()) for p in cleaned.split("\n\n") if p.strip()]
        return "\n\n".join(p for p in paras if len(p) >= 20 and not is_boilerplate_text(p))
    if "\n" in cleaned:
        paras = [" ".join(p.split()) for p in cleaned.splitlines() if p.strip()]
        return "\n\n".join(p for p in paras if len(p) >= 20 and not is_boilerplate_text(p))
    # Split long single-line walls of prose every 3 sentences
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    if len(sentences) <= 4:
        return cleaned
    chunks: list[str] = []
    for i in range(0, len(sentences), 3):
        chunk = " ".join(sentences[i : i + 3]).strip()
        if chunk:
            chunks.append(chunk)
    return "\n\n".join(chunks)


def _extract_next_data_body_raw(raw: str) -> str:
    """Best-effort extraction of article prose embedded in Next.js __NEXT_DATA__ JSON."""
    if not raw or not raw.strip():
        return ""
    try:
        data = json.loads(raw)
    except Exception:
        return ""

    best_raw = ""
    best_is_html = False

    def _walk(node) -> None:
        nonlocal best_raw, best_is_html
        if isinstance(node, dict):
            for k in ("body_html", "bodyHtml", "articleBody", "body", "content"):
                val = node.get(k)
                if isinstance(val, str) and len(val) > max(250, len(best_raw)):
                    best_raw = val
                    best_is_html = "<" in val
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk(item)

    _walk(data)
    if not best_raw:
        return ""
    return (
        clean_html_text(best_raw, max_chars=None, preserve_paragraphs=True)
        if best_is_html
        else _format_plain_paragraphs(best_raw)
    )


def parse_substack_archive(json_text: str, source: Source) -> list[Article]:
    """Parse Substack /api/v1/archive JSON into non-video Article objects."""
    try:
        items = json.loads(json_text)
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    articles: list[Article] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = html.unescape(str(item.get("title") or "")).strip()
        link = str(item.get("canonical_url") or "").strip()
        if not title or not link.startswith("http"):
            continue
        if is_video_content(link, title=title):
            continue
        if item.get("audience") == "only_paid":
            # Keep free posts & free previews only if substantial free text exists
            pass
        raw_html = str(item.get("body_html") or "")
        full_from_feed = (
            clean_html_text(raw_html, max_chars=None, preserve_paragraphs=True)
            if raw_html
            else _format_plain_paragraphs(str(item.get("truncated_body_text") or ""))
        )
        summary = str(item.get("subtitle") or item.get("description") or "").strip()
        if len(summary) < 80 and full_from_feed:
            prose = " ".join(b for b in full_from_feed.split("\n\n") if not b.startswith(("#", ">", "-", "```")))
            prose = " ".join((prose or full_from_feed).split())
            summary = prose[:377].rstrip() + ("..." if len(prose) > 377 else "")
        pub_date = _normalize_date(str(item.get("post_date") or ""))
        author = ""
        bylines = item.get("publishedBylines") or []
        if isinstance(bylines, list) and bylines and isinstance(bylines[0], dict):
            author = str(bylines[0].get("name") or "").strip()
        image_url = str(item.get("cover_image") or "").strip()
        articles.append(
            Article(
                title=" ".join(title.split()),
                url=link,
                source_name=source.name,
                category=source.category,
                published_at=pub_date,
                summary=summary[:420],
                full_text=(
                    full_from_feed
                    if full_from_feed and (len(full_from_feed) > len(summary) or "\n\n" in full_from_feed)
                    else ""
                ),
                raw_snippet=summary[:420],
                author=author[:120],
                image_url=image_url if image_url.startswith("http") else "",
            )
        )
    return articles


def extract_article_details(html_text: str, base_url: str = "", max_chars: Optional[int] = None) -> dict:
    """Extract structured full_text, summary, author, published_at, and image_url from HTML."""
    soup = BeautifulSoup(html_text, "lxml")

    ld_body, ld_author, ld_image = _extract_json_ld_details(soup)
    next_script = soup.find("script", id="__NEXT_DATA__") if not ld_body else None
    next_data_raw = (next_script.string or next_script.get_text() or "") if next_script else ""

    meta_author = ""
    for sel in ('meta[name="author"]', 'meta[property="article:author"]', 'a[rel="author"]', ".byline .author", ".author-name"):
        tag = soup.select_one(sel)
        if tag:
            val = tag.get("content") if tag.name == "meta" else tag.get_text(" ", strip=True)
            if val and not val.startswith("http") and len(val) <= 80:
                meta_author = " ".join(val.split())
                break
    author = meta_author or ld_author

    published_at = ""
    for sel in ('meta[property="article:published_time"]', 'meta[name="pubdate"]', 'meta[name="publishdate"]', "time[datetime]"):
        tag = soup.select_one(sel)
        if tag:
            val = (tag.get("content") if tag.name == "meta" else tag.get("datetime")) or ""
            if val.strip():
                published_at = _normalize_date(val.strip())
                break

    image_url = ld_image
    if not image_url:
        for sel in ('meta[property="og:image"]', 'meta[name="twitter:image"]'):
            tag = soup.select_one(sel)
            if tag and tag.get("content"):
                cand = urljoin(base_url, tag["content"].strip()) if base_url else tag["content"].strip()
                if cand.startswith("http"):
                    image_url = cand
                    break

    meta_desc = ""
    for sel in ('meta[property="og:description"]', 'meta[name="description"]', 'meta[name="twitter:description"]'):
        tag = soup.select_one(sel)
        if tag and tag.get("content"):
            cand = " ".join(tag["content"].split())
            if len(cand) > 40 and not is_boilerplate_text(cand):
                meta_desc = cand
                break

    for tag in soup(["script", "style", "nav", "footer", "aside", "form", "noscript", "svg"]):
        tag.decompose()
    for tag in list(soup.find_all("header")):
        if not _is_protected_article_container(tag):
            tag.decompose()
    for noise_sel in (
        '[class*="newsletter"]',
        '[class*="subscribe"]',
        '[class*="related"]',
        '[class*="recommend"]',
        '[class*="share-"]',
        '[class*="social"]',
        '[class*="cookie"]',
        '[class*="promo"]',
        '[id*="newsletter"]',
        '[id*="comments"]',
        '[class*="comment-"]',
    ):
        for tag in soup.select(noise_sel):
            if tag.parent is not None and not _is_protected_article_container(tag):
                tag.decompose()

    candidates = soup.select(
        '[itemprop="articleBody"], #articlebody, .articlebody, .articleBody, '
        '.available-content .body.markup, .body.markup, .available-content, '
        '.entry-content, .post-content, .article-content, .story-body, '
        'article, main, [role="main"]'
    )
    container = None
    best_score = -1
    for cand in candidates:
        p_chars = sum(len(p.get_text(" ", strip=True)) for p in cand.find_all(["p", "li", "pre"]))
        if p_chars > best_score:
            best_score = p_chars
            container = cand
    if container is None or best_score < 80:
        container = soup.body or container

    blocks: list[str] = []
    seen_blocks: set[str] = set()
    if container:
        container_parents = set(container.parents)
        for el in container.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote", "pre", "figcaption"]):
            if el.name == "p":
                parent_wrap = el.find_parent(["li", "blockquote"])
                if (
                    parent_wrap is not None
                    and parent_wrap is not container
                    and parent_wrap not in container_parents
                    and len(parent_wrap.find_all("p")) <= 1
                ):
                    continue
            if el.name in {"li", "blockquote"} and len(el.find_all("p")) > 1:
                continue
            if el.name == "pre":
                raw_pre = "\n".join(line.rstrip() for line in el.get_text().splitlines() if line.strip())
                if len(raw_pre) > 15 and raw_pre not in seen_blocks:
                    seen_blocks.add(raw_pre)
                    blocks.append(f"```\n{raw_pre}\n```")
                continue

            txt = " ".join(el.get_text(" ", strip=True).split())
            min_len = 8 if el.name in {"h1", "h2", "h3", "h4"} else 20
            if len(txt) < min_len or is_boilerplate_text(txt) or txt in seen_blocks:
                continue
            seen_blocks.add(txt)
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

    full_text = "\n\n".join(blocks)
    if (not full_text or len(full_text) < 160) and container:
        # Fallback for older blogs using <br><br> instead of <p> tags
        raw_container = str(container)
        if "<br" in raw_container.lower():
            br_parts = re.split(r"(?:<br\s*/?>\s*){2,}", raw_container, flags=re.IGNORECASE)
            br_blocks = []
            for part in br_parts:
                t = clean_html_text(part, max_chars=None)
                if len(t) >= 35 and not is_boilerplate_text(t) and t not in seen_blocks:
                    seen_blocks.add(t)
                    br_blocks.append(t)
            if len("\n\n".join(br_blocks)) > len(full_text):
                full_text = "\n\n".join(br_blocks)

    rich_fallback = _format_plain_paragraphs(ld_body) if ld_body else ""
    if not rich_fallback and len(full_text) < 220 and next_data_raw:
        rich_fallback = _extract_next_data_body_raw(next_data_raw)
    if rich_fallback and (len(full_text) < 220 or len(rich_fallback) > len(full_text) + 200):
        full_text = rich_fallback
    if max_chars is not None and max_chars > 0 and len(full_text) > max_chars:
        full_text = full_text[: max_chars - 3].rstrip() + "..."

    if not full_text and meta_desc:
        full_text = meta_desc

    summary = meta_desc
    if not summary and full_text:
        para_texts = [b for b in blocks if not b.startswith(("#", ">", "-", "```"))]
        flat = " ".join(para_texts[:2]) if para_texts else " ".join(full_text.split())
        summary = flat[:377].rstrip() + ("..." if len(flat) > 377 else "")

    return {
        "full_text": full_text,
        "summary": summary,
        "author": author[:120],
        "image_url": image_url,
        "published_at": published_at,
    }


def _fetch_html_with_ssl_fallback(sess: requests.Session, url: str, timeout: int) -> tuple[int, str, str, str]:
    """Fetch HTML with streaming size cap; retry once with verify=False on incomplete SSL chains."""
    def _do_get(verify_ssl: bool) -> tuple[int, str, str, str]:
        with _host_slot(url, max_per_host=4):
            with sess.get(url, headers=DEFAULT_HEADERS, timeout=timeout, stream=True, verify=verify_ssl) as resp:
                final_url = resp.url if resp.url and resp.url.startswith("http") else url
                ctype = resp.headers.get("content-type", "").lower()
                if resp.status_code != 200 or "text/html" not in ctype:
                    return resp.status_code, final_url, ctype, ""
                chunks: list[bytes] = []
                total_bytes = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    chunks.append(chunk)
                    total_bytes += len(chunk)
                    if total_bytes >= 2_500_000:
                        break
                html_text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                return resp.status_code, final_url, ctype, html_text

    try:
        return _do_get(True)
    except requests.exceptions.SSLError:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            return _do_get(False)


def fetch_article_details(url: str, timeout: int = 15, max_chars: Optional[int] = None) -> dict:
    """Resolve URL (including Google News links) and extract full structured article details."""
    resolved = resolve_google_news_url(url, timeout=timeout) if "news.google.com" in url else url
    if is_video_content(resolved):
        return {"resolved_url": resolved, "full_text": "", "summary": "", "author": "", "image_url": "", "published_at": "", "is_video": True, "fetch_ok": True}
    if "news.google.com" in resolved:
        return {"resolved_url": resolved, "full_text": "", "summary": "", "author": "", "image_url": "", "published_at": "", "is_video": False, "fetch_ok": False}

    sess = _get_session()
    try:
        status, final_url, ctype, html_text = _fetch_html_with_ssl_fallback(sess, resolved, timeout)
        if status != 200 or "text/html" not in ctype or not html_text:
            return {"resolved_url": final_url, "full_text": "", "summary": "", "author": "", "image_url": "", "published_at": "", "is_video": False, "fetch_ok": False}
        details = extract_article_details(html_text, base_url=final_url, max_chars=max_chars)
        details["resolved_url"] = final_url
        details["is_video"] = False
        details["fetch_ok"] = len(details.get("full_text", "")) >= 120
        return details
    except Exception:
        return {"resolved_url": resolved, "full_text": "", "summary": "", "author": "", "image_url": "", "published_at": "", "is_video": False, "fetch_ok": False}


def fetch_article_body_snippet(url: str, timeout: int = 12, max_chars: Optional[int] = None) -> str:
    """Fetch a webpage and extract multi-paragraph article text for in-page reading."""
    details = fetch_article_details(url, timeout=timeout, max_chars=max_chars)
    return details.get("full_text", "")


def enrich_articles_with_bodies(
    articles: list[Article],
    max_fetch: Optional[int] = None,
    max_workers: int = 24,
    cached_by_url: Optional[dict[str, dict]] = None,
    resolved_map: Optional[dict[str, str]] = None,
) -> list[Article]:
    """Concurrently resolve URLs & fetch full article details, reusing cached DB bodies when available."""
    cache = cached_by_url or {}
    targets: list[Article] = []

    for art in articles:
        cached = cache.get(art.url)
        if cached and (cached.get("body_fetched") or len(cached.get("full_text", "")) >= 400):
            if len(cached.get("full_text", "")) > len(art.full_text):
                art.full_text = cached["full_text"]
            if len(cached.get("summary", "")) > len(art.summary):
                art.summary = cached["summary"]
            if not art.author and cached.get("author"):
                art.author = cached["author"]
            if not art.image_url and cached.get("image_url"):
                art.image_url = cached["image_url"]
            if not art.key_points and cached.get("key_points"):
                art.key_points = list(cached["key_points"])
            continue

        within_cap = max_fetch is None or max_fetch <= 0 or len(targets) < max_fetch
        if within_cap and (len(art.full_text) < 2500 or "news.google.com" in art.url):
            targets.append(art)

    removed_urls: set[str] = set()
    if targets:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {pool.submit(fetch_article_details, art.url): (art, art.url) for art in targets}
            for future in as_completed(future_map):
                art, orig_url = future_map[future]
                try:
                    details = future.result()
                except Exception:
                    continue
                if details.get("is_video"):
                    removed_urls.add(art.url)
                    continue
                resolved = details.get("resolved_url", "")
                if resolved and resolved.startswith("http") and "news.google.com" not in resolved:
                    if resolved != orig_url and resolved_map is not None:
                        resolved_map[orig_url] = resolved
                    art.url = resolved
                body = details.get("full_text", "")
                setattr(art, "_fetch_ok", bool(details.get("fetch_ok") or len(body) >= 200))
                if body and len(body) > len(art.full_text):
                    art.full_text = body
                ext_sum = details.get("summary", "")
                if len(art.summary) < 160 or art.summary.strip().lower() in {"comments", "read more"}:
                    if ext_sum and len(ext_sum) > len(art.summary):
                        art.summary = ext_sum
                    elif body:
                        flat = " ".join(
                            b for b in body.split("\n\n") if not b.startswith(("#", ">", "-", "```"))
                        )
                        flat = " ".join((flat or body).split())
                        art.summary = flat[:377].rstrip() + ("..." if len(flat) > 377 else "")
                if not art.author and details.get("author"):
                    art.author = details["author"]
                if not art.image_url and details.get("image_url"):
                    art.image_url = details["image_url"]
                if not art.published_at and details.get("published_at"):
                    art.published_at = details["published_at"]

    cleaned_articles: list[Article] = []
    for art in articles:
        if art.url in removed_urls:
            continue
        if not art.key_points:
            art.key_points = derive_key_points(art.title, art.full_text, art.summary)
        cleaned_articles.append(art)
    return cleaned_articles


def _parse_single_response(resp_text: str, content_type: str, source: Source) -> list[Article]:
    if source.source_type == "json_substack" or "application/json" in content_type:
        return parse_substack_archive(resp_text, source)
    if source.source_type in {"rss", "atom"} or "xml" in content_type or resp_text.lstrip().startswith("<"):
        if source.source_type == "html" and not resp_text.lstrip().startswith("<?xml"):
            return parse_html_blog(resp_text, source)
        parsed = parse_rss_or_atom(resp_text, source)
        if not parsed and source.source_type == "html":
            parsed = parse_html_blog(resp_text, source)
        return parsed
    return parse_html_blog(resp_text, source)


def _next_page_url(base_url: str, page_num: int, resp_text: str, source: Source) -> str:
    if source.source_type == "json_substack":
        sep = "&" if "?" in base_url else "?"
        return f"{base_url}{sep}offset={(page_num - 1) * 25}"
    if source.source_type in {"rss", "atom"}:
        sep = "&" if "?" in base_url else "?"
        return f"{base_url}{sep}paged={page_num}"
    soup = BeautifulSoup(resp_text, "lxml")
    nxt = soup.select_one('a[rel="next"], link[rel="next"], .nav-previous a, a.next')
    if nxt and nxt.get("href"):
        cand = urljoin(base_url, nxt["href"].strip())
        if cand.startswith("http") and cand != base_url:
            return cand
    return ""


def fetch_source(source: Source, timeout: int = 12) -> tuple[Source, list[Article], str]:
    """Fetch and parse a single source safely (including optional pagination). Returns (source, articles, error)."""
    if not source.enabled:
        return source, [], ""
    sess = _get_session()
    collected: list[Article] = []
    seen_urls: set[str] = set()
    page_url = source.url
    max_pages = max(1, int(getattr(source, "max_pages", 1)))

    try:
        for page_idx in range(1, max_pages + 1):
            with _host_slot(page_url, max_per_host=4):
                resp = sess.get(page_url, headers=DEFAULT_HEADERS, timeout=timeout)
            if page_idx > 1 and resp.status_code != 200:
                break
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            parsed = _parse_single_response(resp.text, content_type, source)
            added_here = 0
            for art in parsed:
                if art.url not in seen_urls:
                    seen_urls.add(art.url)
                    collected.append(art)
                    added_here += 1
            if page_idx >= max_pages or added_here == 0:
                break
            next_url = _next_page_url(source.url if source.source_type != "html" else page_url, page_idx + 1, resp.text, source)
            if not next_url or next_url == page_url:
                break
            page_url = next_url
        return source, collected, ""
    except Exception as exc:
        if collected:
            return source, collected, ""
        return source, [], str(exc)


def fetch_all_sources(
    sources: list[Source], max_workers: int = 16, timeout: int = 12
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
