"""Optional Google Gemini API integration for curation and source discovery."""

import json
import logging
import os
from pathlib import Path
import re
from typing import Optional

import requests

from scraper.filters import is_video_content
from scraper.models import Article, Source

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"


def load_gemini_api_key(env_path: Optional[Path] = None) -> str:
    """Read GEMINI_API_KEY from environment or local .env file."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key

    candidate = env_path or Path(".env")
    if candidate.exists():
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "GEMINI_API_KEY":
                return v.strip().strip('"').strip("'")
    return ""


def _extract_json_payload(text: str) -> Optional[dict | list]:
    """Parse JSON from raw text or fenced markdown JSON blocks."""
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        return None


class GeminiCurator:
    """Uses Gemini REST API (free tier compatible) when GEMINI_API_KEY is available."""

    def __init__(self, api_key: Optional[str] = None, model: str = DEFAULT_GEMINI_MODEL):
        self.api_key = (api_key if api_key is not None else load_gemini_api_key()).strip()
        self.model = model

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _generate(
        self,
        prompt: str,
        json_mode: bool = True,
        use_search_grounding: bool = False,
        timeout: int = 25,
    ) -> str:
        url = f"{GEMINI_API_BASE}/{self.model}:generateContent"
        payload: dict = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.3},
        }
        if json_mode and not use_search_grounding:
            payload["generationConfig"]["responseMimeType"] = "application/json"
        if use_search_grounding:
            payload["tools"] = [{"google_search": {}}]

        resp = requests.post(
            url,
            params={"key": self.api_key},
            json=payload,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        return "".join(part.get("text", "") for part in parts)

    def curate_articles(
        self,
        articles: list[Article],
        interests: list[str],
        topic: str = "",
        limit: int = 15,
    ) -> tuple[list[Article], bool]:
        """Rank and summarize candidate articles using Gemini.

        Returns (curated_articles, gemini_used). Falls back gracefully on errors.
        """
        if not self.available or not articles:
            return articles[:limit], False

        pool = articles[:40]
        compact_items = [
            {
                "id": idx,
                "title": a.title,
                "source": a.source_name,
                "category": a.category,
                "url": a.url,
                "excerpt": (a.full_text[:900] if len(a.full_text) > len(a.summary) else a.summary[:400]),
            }
            for idx, a in enumerate(pool)
        ]

        focus = topic or ", ".join(interests[:10])
        prompt = (
            "You are a sharp curator building a daily newspaper feed for a 21-year-old CS major "
            "who loves: (1) cybersecurity & hacking incidents, (2) computer science & software engineering blogs, "
            "(3) world economy & geopolitics, (4) movies & film criticism, (5) borderline brain-rot internet & pop-culture lore, "
            "(6) international Christianity news/essays, and (7) Ethiopia / East Africa news. "
            f"Current focus: {focus}.\n"
            "Rules:\n"
            "1. EXCLUDE video links, trailers, podcasts, promotional webinars, and shallow clickbait.\n"
            "2. Balance the selection across these diverse topics rather than picking only one topic.\n"
            f"3. Return JSON object: {{\"selected\": [{{\"id\": int, \"score\": number_1_to_10, "
            "\"reason\": \"1 crisp sentence why it matters\", "
            "\"summary\": \"2-3 informative sentences with concrete facts\", "
            "\"key_points\": [\"takeaway 1\", \"takeaway 2\", \"takeaway 3\"], "
            "\"tags\": [\"tag1\", \"tag2\"]}}]}} with at most "
            f"{limit} items, ordered best first.\n\n"
            f"Candidates:\n{json.dumps(compact_items, ensure_ascii=False)}"
        )

        try:
            raw = self._generate(prompt, json_mode=True, use_search_grounding=False)
            parsed = _extract_json_payload(raw)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("selected"), list):
                return articles[:limit], False

            curated: list[Article] = []
            seen_ids: set[int] = set()
            for item in parsed["selected"]:
                idx = item.get("id")
                if not isinstance(idx, int) or idx < 0 or idx >= len(pool) or idx in seen_ids:
                    continue
                seen_ids.add(idx)
                art = pool[idx]
                art.score = round(float(item.get("score", art.score)), 2)
                if item.get("reason"):
                    art.curated_reason = str(item["reason"]).strip()
                if item.get("summary"):
                    art.summary = str(item["summary"]).strip()
                if isinstance(item.get("key_points"), list) and item["key_points"]:
                    art.key_points = [str(kp).strip() for kp in item["key_points"][:4] if str(kp).strip()]
                if isinstance(item.get("tags"), list) and item["tags"]:
                    art.tags = [str(t).strip().lower() for t in item["tags"][:5]]
                curated.append(art)

            return (curated if curated else articles[:limit]), bool(curated)
        except Exception as exc:
            logger.warning("Gemini curation unavailable, using heuristic ranking: %s", exc)
            return articles[:limit], False

    def discover_sources(self, topic: str, max_sources: int = 5) -> list[Source]:
        """Ask Gemini to recommend free non-video RSS/blog sources for a topic."""
        if not self.available or not topic.strip():
            return []

        prompt = (
            f"Suggest up to {max_sources} free, publicly accessible text blogs or news RSS/Atom feeds "
            f"about: {topic}. No YouTube, TikTok, or video channels. "
            'Return JSON: {"sources": [{"name": str, "url": str, "source_type": "rss"|"atom"|"html", "category": str}]}.'
        )
        try:
            # Try with Search grounding first, fall back to standard generation
            try:
                raw = self._generate(prompt, json_mode=False, use_search_grounding=True)
            except Exception:
                raw = self._generate(prompt, json_mode=True, use_search_grounding=False)

            parsed = _extract_json_payload(raw)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("sources"), list):
                return []

            discovered: list[Source] = []
            for entry in parsed["sources"]:
                url = str(entry.get("url", "")).strip()
                name = str(entry.get("name", "")).strip()
                if not url.startswith("http") or not name or is_video_content(url, name):
                    continue
                discovered.append(
                    Source(
                        name=name,
                        url=url,
                        source_type=str(entry.get("source_type", "rss")).lower(),
                        category=str(entry.get("category", "discovered")).lower(),
                        enabled=True,
                    )
                )
            return discovered
        except Exception as exc:
            logger.warning("Gemini source discovery failed: %s", exc)
            return []
