#!/usr/bin/env python3
"""Publish recent football news from RSS feeds to a Telegram channel."""

from __future__ import annotations

import email.utils
import hashlib
import html
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import time
import uuid
from difflib import SequenceMatcher
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
from datetime import datetime, timezone


LOG = logging.getLogger("football_news_bot")
HISTORY_PATH = Path(os.environ.get("HISTORY_FILE", "data/history.json"))
HISTORY_TTL_SECONDS = 24 * 60 * 60
MAX_ARTICLE_AGE_SECONDS = 48 * 60 * 60
MAX_ITEMS_PER_RUN = 30
MAX_SUMMARY_LENGTH = 650
MAX_CONTENT_LENGTH = 8000
MAX_IMAGE_BYTES = 9_000_000
MAX_CAPTION_LENGTH = 1024
MAX_POLL_QUESTION = 300
MAX_POLL_OPTION = 100
USER_AGENT = "Mozilla/5.0 (compatible; FootballTransfersNewsBot/1.0; +https://github.com/)"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}
PROMO_PATTERN = re.compile(
    r"(download (?:the|our)\b.{0,60}?\bapp\b"
    r"|app for all the latest"
    r"|straight to your phone"
    r"|subscribe(?: to| now| today)?\b"
    r"|newsletter"
    r"|follow us(?: on)?\b"
    r"|click here"
    r"|sign up (?:to|for|now)"
    r"|advertisement"
    r"|share (?:this|the) (?:article|story)"
    r"|read more:"
    r"|listen to (?:the|our).{0,40}podcast"
    r"|get the latest .{0,40}(?:news|updates)"
    r"|betting odds|place a bet"
    r"|buy (?:tickets|now)|shop now"
    r"|we may earn|affiliate)",
    re.I,
)
NON_NEWS_TITLE_PATTERN = re.compile(
    r"\b(?:tips?|best bets?|betting|odds|predictions?"
    r"|how to watch|where to watch|live stream(?:ing)?"
    r"|tv (?:channel|schedule)|what time|kick-?off time"
    r"|quiz|giveaway|win tickets)\b",
    re.I,
)
NON_NEWS_URL_PATTERN = re.compile(
    r"/(?:betting|tips|how-to-watch|where-to-watch|competitions?/win|shop|deals?)(?:/|$)",
    re.I,
)
WOMEN_FOOTBALL_PATTERN = re.compile(
    r"\b(?:women'?s?|wsl|nwsl|uwcl|ladies|matildas|lionesses)\b",
    re.I,
)
OTHER_SPORT_PATTERN = re.compile(
    r"\b(?:cricket|rugby|tennis|formula ?1|f1|boxing|ufc|basketball|nba|nfl"
    r"|baseball|golf|darts|snooker|athletics|cycling|swimming|motogp|wrestling)\b",
    re.I,
)
TITLE_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "for", "on", "with", "as",
    "at", "by", "from", "is", "are", "was", "were", "be", "been", "will", "would",
    "can", "could", "may", "might", "has", "have", "had", "new", "says", "say",
    "report", "reports", "latest", "update", "updates", "after", "before", "over",
}


def load_dotenv(path: Path = Path(".env")) -> None:
    """Load KEY=VALUE pairs without overriding variables already set."""
    if not path.is_file():
        return
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"{path}:{line_number}: expected KEY=VALUE.")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


class HTMLTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.images: list[str] = []
        self._ignored_tags = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = local_name(tag)
        if tag in {"script", "style"}:
            self._ignored_tags += 1
        if tag == "img":
            image = dict(attrs).get("src")
            if image:
                self.images.append(image)
        if tag in {"br", "p", "div", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = local_name(tag)
        if tag in {"script", "style"} and self._ignored_tags:
            self._ignored_tags -= 1
        if tag in {"p", "div", "li"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._ignored_tags:
            self.parts.append(data)


def html_text(value: str) -> tuple[str, list[str]]:
    parser = HTMLTextParser()
    parser.feed(value)
    text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
    return text, parser.images


def strip_promotions(value: str) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", value).strip())
    kept = [
        sentence
        for sentence in sentences
        if sentence and not PROMO_PATTERN.search(sentence) and not sentence.isupper()
    ]
    return " ".join(kept).strip()


def looks_like_non_news(title: str, link: str) -> bool:
    return bool(
        NON_NEWS_TITLE_PATTERN.search(title)
        or NON_NEWS_URL_PATTERN.search(link)
        or WOMEN_FOOTBALL_PATTERN.search(title)
        or WOMEN_FOOTBALL_PATTERN.search(link)
        or OTHER_SPORT_PATTERN.search(title)
        or OTHER_SPORT_PATTERN.search(link)
    )


def normalize_title(title: str) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return " ".join(word for word in words if word not in TITLE_STOPWORDS)


def titles_similar(first: str, second: str) -> bool:
    left, right = normalize_title(first), normalize_title(second)
    if not left or not right:
        return False
    return SequenceMatcher(None, left, right).ratio() >= 0.85


def usable_image_url(value: str) -> bool:
    path = urlsplit(value).path.lower()
    return bool(value) and not any(
        marker in path for marker in ("logo", "icon", "favicon", "placeholder", "sprite")
    )


CONTENT_CONTAINER_PATTERN = re.compile(
    r"(?:article|entry|post|story)[-_](?:content|body|text)|articlebody", re.I
)
SKIP_TAGS = {"script", "style", "noscript", "nav", "footer", "aside", "form", "svg", "iframe"}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
ARTICLE_TYPES = {"article", "newsarticle", "blogposting", "reportagenewsarticle", "analysisnewsarticle"}


class ArticlePageParser(HTMLParser):
    """Extract article text, metadata, and candidate images from a news page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.paragraphs: list[tuple[str, bool]] = []
        self.images: list[str] = []
        self.json_ld: list[str] = []
        self._stack: list[tuple[str, bool]] = []
        self._content_depth = 0
        self._skip_depth = 0
        self._buffer: list[str] | None = None
        self._buffer_tag = ""
        self._buffer_is_content = False
        self._in_script = False
        self._script_type = ""
        self._script_buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = local_name(tag)
        attributes = {key.lower(): value or "" for key, value in attrs}
        if tag == "meta":
            name = (attributes.get("property") or attributes.get("name") or "").lower()
            content = attributes.get("content")
            if name and content:
                self.meta.setdefault(name, content)
            return
        if tag == "script":
            self._in_script = True
            self._script_type = attributes.get("type", "").lower()
            self._script_buffer = []
            self._skip_depth += 1
            return
        if tag == "img":
            image = (
                attributes.get("src")
                or attributes.get("data-src")
                or attributes.get("data-lazy-src")
                or attributes.get("data-original")
            )
            if image and not image.startswith("data:") and usable_image_url(image):
                self.images.append(image)
            return
        if tag in SKIP_TAGS:
            self._skip_depth += 1
        is_content = tag in {"article", "main"} or bool(
            CONTENT_CONTAINER_PATTERN.search(attributes.get("class", ""))
            or CONTENT_CONTAINER_PATTERN.search(attributes.get("id", ""))
        )
        if tag in VOID_TAGS:
            return
        self._stack.append((tag, is_content))
        if is_content:
            self._content_depth += 1
        if tag in {"p", "h2", "h3", "li"} and self._buffer is None:
            self._buffer = []
            self._buffer_tag = tag
            self._buffer_is_content = self._content_depth > 0

    def handle_endtag(self, tag: str) -> None:
        tag = local_name(tag)
        if tag == "script" and self._in_script:
            if "ld+json" in self._script_type:
                self.json_ld.append("".join(self._script_buffer))
            self._in_script = False
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if tag in SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        if tag == self._buffer_tag and self._buffer is not None:
            text = strip_promotions(" ".join(self._buffer))
            if len(text) > 20:
                self.paragraphs.append((text, self._buffer_is_content))
            self._buffer = None
            self._buffer_tag = ""
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                for _, was_content in self._stack[index:]:
                    if was_content:
                        self._content_depth -= 1
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buffer.append(data)
        elif self._skip_depth == 0 and self._buffer is not None:
            self._buffer.append(data)


def _json_ld_article(raw_blocks: list[str], base_url: str) -> tuple[str, str]:
    best_body, best_image = "", ""
    for raw in raw_blocks:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        queue = data if isinstance(data, list) else [data]
        while queue:
            item = queue.pop(0)
            if isinstance(item, list):
                queue.extend(item)
                continue
            if not isinstance(item, dict):
                continue
            queue.extend(value for value in item.values() if isinstance(value, (dict, list)))
            kind = item.get("@type", "")
            kinds = kind if isinstance(kind, list) else [kind]
            if not any(str(value).lower() in ARTICLE_TYPES for value in kinds):
                continue
            body = item.get("articleBody") or item.get("text") or ""
            if isinstance(body, str) and len(body) > len(best_body):
                best_body = body
            image = item.get("image")
            if isinstance(image, list):
                image = image[0] if image else ""
            if isinstance(image, dict):
                image = image.get("url", "")
            if isinstance(image, str) and image:
                best_image = normalize_url(urljoin(base_url, image))
    return best_body, best_image


def parse_article_page(page: bytes, url: str) -> dict[str, str]:
    parser = ArticlePageParser()
    parser.feed(page.decode("utf-8", errors="replace"))
    parser.close()
    jsonld_body, jsonld_image = _json_ld_article(parser.json_ld, url)
    content_paragraphs = [text for text, is_content in parser.paragraphs if is_content]
    all_paragraphs = [text for text, _ in parser.paragraphs]
    body = jsonld_body if len(jsonld_body) >= 400 else "\n".join(content_paragraphs)
    if len(body) < 300:
        body = "\n".join(all_paragraphs)
    if len(body) < 200:
        body = parser.meta.get("og:description") or parser.meta.get("description") or body
    body = strip_promotions(re.sub(r"\s+", " ", body))

    page_image = ""
    for key in ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"):
        candidate = parser.meta.get(key, "")
        if candidate:
            page_image = normalize_url(urljoin(url, candidate))
            if page_image:
                break
    if not page_image:
        page_image = jsonld_image
    fallback_image = ""
    for candidate in parser.images:
        normalized = normalize_url(urljoin(url, candidate))
        if normalized:
            fallback_image = normalized
            break
    return {"content": body, "image": page_image, "fallback_image": fallback_image}


def enrich_article(article: dict[str, str | float]) -> bool:
    """Fetch the full article page so truncated feeds still get full text and an image."""
    url = str(article["link"])
    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    try:
        with urlopen(request, timeout=25) as response:
            content_type = response.headers.get("Content-Type", "")
            if "html" not in content_type.lower():
                return False
            page = response.read(3_000_001)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        LOG.warning("Could not fetch full article %s: %s", url, error)
        return False
    if len(page) > 3_000_000:
        LOG.warning("Article page is larger than 3 MB: %s", url)
        return False
    extracted = parse_article_page(page, url)
    if extracted["content"] and len(extracted["content"]) > len(str(article.get("content", ""))):
        article["content"] = extracted["content"]
    if extracted["image"]:
        article["image"] = extracted["image"]
    elif not article.get("image") and extracted["fallback_image"]:
        article["image"] = extracted["fallback_image"]
    return True


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def child_text(element: ET.Element, *names: str) -> str:
    wanted = {name.lower() for name in names}
    for child in element:
        if local_name(child.tag) in wanted:
            value = " ".join(part.strip() for part in child.itertext() if part.strip())
            if value:
                return value
    return ""


def child_markup(element: ET.Element, *names: str) -> str:
    """Return inner content while preserving inline HTML such as <img> tags."""
    for name in names:
        wanted = name.lower()
        for child in element:
            if local_name(child.tag) == wanted:
                parts = [child.text or ""]
                parts.extend(ET.tostring(sub, encoding="unicode") for sub in child)
                value = "".join(parts).strip()
                if value:
                    return value
    return ""


def normalize_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    query = [
        (key, val)
        for key, val in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), "")
    )


def parse_date(value: str) -> float | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def entry_image(entry: ET.Element, feed_url: str, description_images: list[str]) -> str:
    for child in entry.iter():
        name = local_name(child.tag)
        if name in {"enclosure", "content", "thumbnail"}:
            media_url = child.attrib.get("url")
            media_type = child.attrib.get("type", "")
            is_image = (
                name == "thumbnail"
                or media_type.startswith("image/")
                or child.attrib.get("medium", "").lower() == "image"
                or not media_type
            )
            if media_url and is_image:
                candidate = normalize_url(urljoin(feed_url, media_url))
                if candidate:
                    return candidate
    for image in description_images:
        candidate = normalize_url(urljoin(feed_url, image))
        if candidate:
            return candidate
    return ""


def parse_feed(xml_data: bytes, feed_url: str, now: float) -> list[dict[str, str | float]]:
    root = ET.fromstring(xml_data)
    entries = [node for node in root.iter() if local_name(node.tag) in {"item", "entry"}]
    parsed_entries: list[dict[str, str | float]] = []
    for entry in entries:
        title = child_text(entry, "title")
        link = ""
        for child in entry:
            if local_name(child.tag) == "link":
                link = child.attrib.get("href", "") or "".join(child.itertext()).strip()
                if link:
                    break
        link = normalize_url(urljoin(feed_url, link))
        if not title or not link:
            continue

        content = child_markup(entry, "encoded", "content", "description", "summary")
        description, images = html_text(content)
        published_text = child_text(entry, "published", "pubdate", "date", "updated")
        published = parse_date(published_text)
        if published is not None and (now - published > MAX_ARTICLE_AGE_SECONDS or published > now + 3600):
            continue

        image = entry_image(entry, feed_url, images)
        identity = child_text(entry, "guid", "id") or link
        key = hashlib.sha256(normalize_url(identity).encode("utf-8") or link.encode("utf-8")).hexdigest()
        parsed_entries.append(
            {
                "key": key,
                "title": html.unescape(title).strip(),
                "description": description[:5000],
                "content": description[:5000],
                "link": link,
                "image": image,
                "published_at": published or now,
            }
        )
    return parsed_entries


def load_config() -> tuple[list[str], str, str, str]:
    raw_feeds = os.environ.get("RSS_FEEDS", "")
    try:
        feeds = json.loads(raw_feeds)
    except json.JSONDecodeError as error:
        raise ValueError("RSS_FEEDS must be a JSON array of RSS/Atom URLs.") from error
    if not isinstance(feeds, list) or not feeds or not all(isinstance(url, str) for url in feeds):
        raise ValueError("RSS_FEEDS must be a non-empty JSON array of URLs.")
    normalized_feeds = [normalize_url(url) for url in feeds]
    if any(not url for url in normalized_feeds):
        raise ValueError("Every RSS_FEEDS entry must be an HTTP(S) URL.")

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    channel = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    missing = [
        name
        for name, value in (
            ("TELEGRAM_BOT_TOKEN", token),
            ("TELEGRAM_CHANNEL_ID", channel),
            ("DEEPSEEK_API_KEY", api_key),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")
    return normalized_feeds, token, channel, api_key


def load_history(now: float) -> tuple[list[dict[str, object]], bool]:
    if not HISTORY_PATH.exists():
        return [], False
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Could not read history file {HISTORY_PATH}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError(f"History file {HISTORY_PATH} must contain an 'entries' array.")
    entries = data["entries"]
    if any(not isinstance(item, dict) or not isinstance(item.get("key"), str) for item in entries):
        raise ValueError(f"History file {HISTORY_PATH} contains an invalid entry.")
    fresh = [item for item in entries if float(item.get("expires_at", 0)) > now]
    return fresh, len(fresh) != len(entries)


def save_history(entries: list[dict[str, object]]) -> None:
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = HISTORY_PATH.with_suffix(HISTORY_PATH.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps({"entries": entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(HISTORY_PATH)


def http_json(url: str, payload: dict[str, object], headers: dict[str, str]) -> dict[str, object]:
    body = json.dumps(payload).encode("utf-8")
    request = Request(url, data=body, headers=headers, method="POST")
    safe_url = re.sub(r"(api\.telegram\.org/bot)[^/]+", r"\1<redacted>", url)
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"API request to {safe_url} failed ({error.code}): {detail}") from error
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"API request to {safe_url} failed: {error}") from error
    if not isinstance(result, dict):
        raise RuntimeError(f"API request to {safe_url} returned an invalid response.")
    return result


def summarize_article(
    article: dict[str, str | float],
    recent_posts: list[dict[str, object]],
    api_key: str,
) -> tuple[bool, bool, str, dict[str, object] | None]:
    """Return (is_news, duplicate, summary, poll)."""
    recent = []
    for item in recent_posts:
        if item.get("status") != "posted":
            continue
        stored_poll = item.get("poll")
        recent.append(
            {
                "title": item.get("title", ""),
                "summary": item.get("summary", ""),
                "poll": (
                    stored_poll.get("question", "")
                    if isinstance(stored_poll, dict)
                    else ""
                ),
            }
        )
    recent = recent[-100:]
    messages = [
        {
            "role": "system",
            "content": (
                "You are the editor of a football news Telegram channel called Football Transfers. "
                "Return JSON only with booleans 'is_news', 'duplicate', string 'summary' and "
                "optional object 'poll', like "
                '{"is_news": true, "duplicate": false, "summary": "...", "poll": null}. '
                "Set is_news to true only for genuine football news: transfers, contracts, "
                "injuries, club, player or manager developments, results and other newsworthy "
                "football events. Set is_news to false for promotional or sponsored content, app "
                "or subscription pitches, betting tips or odds, TV schedules, how or where to "
                "watch, quizzes, giveaways, shopping offers, women's football content, other "
                "sports, and anything that is not reporting men's football (soccer) news. "
                "Set duplicate to true when the item reports substantially the "
                "same story as a recent post; a materially different update about the same player "
                "can be new. Never invent facts or present rumours as confirmed. If is_news is "
                "true and duplicate is false, write 'summary' as 2-3 short factual sentences, "
                "maximum 600 characters, in a neutral sports-news tone. Remove all app, download, "
                "subscription, newsletter, betting and call-to-action language. Use plain text, "
                "no hashtags, and at most one fitting football emoji. "
                "Set 'poll' only when a simple, relevant, neutral question would genuinely boost "
                "engagement for this story; do not add a poll to every post. A good poll asks "
                "fans for a prediction or opinion in 2-4 short options (max 100 characters each) "
                "and a question under 300 characters. Never use polls for factual quizzes, "
                "betting, sponsored content, or leading/inflammatory questions. Never repeat a "
                "poll question or poll idea that already appears in recent_posts' poll field "
                "within the last 24 hours; choose a clearly different angle or return null. "
                "Otherwise set 'poll' to null. Example poll: "
                '{"question": "Who should sign him?", "options": ["Arsenal", "Juventus"]}.'
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {
                    "recent_posts": recent,
                    "new_item": {
                        "title": article["title"],
                        "content": str(article.get("content", ""))[:MAX_CONTENT_LENGTH],
                        "source": urlsplit(str(article["link"])).netloc,
                    },
                },
                ensure_ascii=False,
            ),
        },
    ]
    request_body: dict[str, object] = {
        "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-flash"),
        "messages": messages,
        "response_format": {"type": "json_object"},
        "thinking": {"type": "disabled"},
        "temperature": 0.3,
        "max_tokens": 500,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    decision: object = None
    for attempt in range(2):
        result = http_json(DEEPSEEK_URL, request_body, headers)
        try:
            content = result["choices"][0]["message"]["content"]  # type: ignore[index]
            decision = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            if attempt == 0:
                LOG.warning("DeepSeek returned non-JSON content; retrying once.")
                continue
            raise RuntimeError("DeepSeek returned an invalid summary response.")
        break
    if not isinstance(decision, dict):
        raise RuntimeError("DeepSeek returned an invalid summary response.")
    for field in ("is_news", "duplicate"):
        if not isinstance(decision.get(field), bool):
            raise RuntimeError(f"DeepSeek response must contain a boolean '{field}' field.")
    summary = decision.get("summary", "")
    if not isinstance(summary, str):
        raise RuntimeError("DeepSeek response must contain a string 'summary' field.")
    summary = strip_promotions(summary)
    if not decision["is_news"] or decision["duplicate"]:
        return decision["is_news"], decision["duplicate"], "", None
    if not summary or len(summary) > MAX_SUMMARY_LENGTH:
        raise RuntimeError(
            f"DeepSeek summary must be between 1 and {MAX_SUMMARY_LENGTH} characters."
        )
    return True, False, summary, validate_poll(decision.get("poll"))


def validate_poll(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        LOG.warning("Ignoring poll because it is not a JSON object.")
        return None
    question = value.get("question")
    options = value.get("options")
    if not isinstance(question, str) or not isinstance(options, list):
        LOG.warning("Ignoring poll without a question or options list.")
        return None
    question = re.sub(r"\s+", " ", question).strip()
    cleaned_options: list[str] = []
    for option in options:
        if not isinstance(option, str):
            LOG.warning("Ignoring poll with a non-text option.")
            return None
        option = re.sub(r"\s+", " ", option).strip()
        if option and option not in cleaned_options:
            cleaned_options.append(option)
    if not 1 <= len(question) <= MAX_POLL_QUESTION:
        LOG.warning("Ignoring poll with an invalid question length.")
        return None
    if not 2 <= len(cleaned_options) <= 10:
        LOG.warning("Ignoring poll that does not have 2-10 unique options.")
        return None
    if any(len(option) > MAX_POLL_OPTION for option in cleaned_options):
        LOG.warning("Ignoring poll with an option longer than %d characters.", MAX_POLL_OPTION)
        return None
    return {"question": question, "options": cleaned_options}


def build_caption(article: dict[str, str | float], summary: str) -> str:
    title = html.escape(str(article["title"]))
    prefix = f"<b>{title}</b>\n\n"
    budget = MAX_CAPTION_LENGTH - len(prefix)
    escaped_summary = html.escape(summary)
    if len(escaped_summary) > budget:
        trimmed = summary[: max(0, budget - 1)]
        escaped_summary = html.escape(trimmed.rsplit(" ", 1)[0] + "…")
    return f"{prefix}{escaped_summary}"


def download_image(url: str, referer: str) -> tuple[bytes, str, str] | None:
    request = Request(
        url,
        headers={"User-Agent": USER_AGENT, "Referer": referer, "Accept": "image/*,*/*;q=0.8"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            data = response.read(MAX_IMAGE_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        LOG.warning("Could not download image %s: %s", url, error)
        return None
    if len(data) > MAX_IMAGE_BYTES or not data:
        LOG.warning("Image is too large or empty: %s", url)
        return None
    if not content_type.startswith("image/"):
        LOG.warning("Image URL returned %s instead of an image: %s", content_type or "unknown", url)
        return None
    extension = {"image/png": "png", "image/webp": "webp"}.get(content_type, "jpg")
    return data, content_type, f"photo.{extension}"


def telegram_multipart(
    token: str, channel: str, caption: str, image: tuple[bytes, str, str]
) -> dict[str, object]:
    data, content_type, filename = image
    boundary = f"----FootballBot{uuid.uuid4().hex}"
    fields = {"chat_id": channel, "parse_mode": "HTML", "caption": caption}
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    chunks.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'
        ).encode()
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    request = Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram photo upload failed ({error.code}): {detail}") from error
    except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Telegram photo upload failed: {error}") from error
    if not isinstance(result, dict):
        raise RuntimeError("Telegram photo upload returned an invalid response.")
    return result


def telegram_post(
    article: dict[str, str | float], summary: str, token: str, channel: str
) -> None:
    image_url = str(article.get("image", ""))
    if not image_url:
        raise RuntimeError("Refusing to publish without an image.")
    caption = build_caption(article, summary)
    image = download_image(image_url, str(article["link"]))
    if image is not None:
        result = telegram_multipart(token, channel, caption, image)
    else:
        result = http_json(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            {"chat_id": channel, "parse_mode": "HTML", "photo": image_url, "caption": caption},
            {"Content-Type": "application/json"},
        )
    if result.get("ok") is not True:
        raise RuntimeError(f"Telegram rejected the post: {result}")


def telegram_send_poll(
    poll: dict[str, object], token: str, channel: str
) -> None:
    result = http_json(
        f"https://api.telegram.org/bot{token}/sendPoll",
        {
            "chat_id": channel,
            "question": poll["question"],
            "options": poll["options"],
            "is_anonymous": True,
            "allows_multiple_answers": False,
        },
        {"Content-Type": "application/json"},
    )
    if result.get("ok") is not True:
        raise RuntimeError(f"Telegram rejected the poll: {result}")


def fetch_feed(url: str, now: float) -> list[dict[str, str | float]]:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=20) as response:
            content = response.read(5_000_001)
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Could not fetch RSS feed {url}: {error}") from error
    if len(content) > 5_000_000:
        raise RuntimeError(f"RSS feed is larger than 5 MB: {url}")
    try:
        return parse_feed(content, url, now)
    except ET.ParseError as error:
        raise RuntimeError(f"RSS feed is not valid XML ({url}): {error}") from error


def history_entry(
    article: dict[str, str | float],
    now: float,
    status: str,
    summary: str = "",
    poll: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "key": article["key"],
        "title": article["title"],
        "summary": summary,
        "poll": poll,
        "status": status,
        "recorded_at": now,
        "expires_at": now + HISTORY_TTL_SECONDS,
    }


def polls_similar(first: dict[str, object], second: dict[str, object]) -> bool:
    left = normalize_title(str(first.get("question", "")))
    right = normalize_title(str(second.get("question", "")))
    if not left or not right:
        return False
    ratio = SequenceMatcher(None, left, right).ratio()
    if ratio >= 0.75:
        return True
    left_options = sorted(
        normalize_title(str(option)) for option in first.get("options", [])
    )
    right_options = sorted(
        normalize_title(str(option)) for option in second.get("options", [])
    )
    return bool(left_options) and left_options == right_options and ratio >= 0.5


def run() -> None:
    load_dotenv()
    feeds, token, channel, api_key = load_config()
    now = time.time()
    history, pruned = load_history(now)
    known_keys = {str(item["key"]) for item in history}
    if pruned:
        save_history(history)

    articles: dict[str, dict[str, str | float]] = {}
    successful_feeds = 0
    for feed_url in feeds:
        try:
            feed_articles = fetch_feed(feed_url, now)
        except RuntimeError:
            LOG.exception("Skipping unavailable feed %s", feed_url)
            continue
        successful_feeds += 1
        for article in feed_articles:
            if article["key"] not in known_keys:
                articles.setdefault(str(article["key"]), article)
    if successful_feeds == 0:
        raise RuntimeError("All RSS feeds failed; check the feed URLs and network access.")

    candidates = sorted(
        articles.values(), key=lambda item: float(item["published_at"]), reverse=True
    )[:MAX_ITEMS_PER_RUN]
    if not candidates:
        LOG.info("No new football stories found.")
        return

    for article in candidates:
        key = str(article["key"])
        posted_titles = [
            str(item["title"]) for item in history if item.get("status") == "posted"
        ]
        if any(titles_similar(str(article["title"]), title) for title in posted_titles):
            history.append(history_entry(article, time.time(), "duplicate"))
            save_history(history)
            known_keys.add(key)
            LOG.info("Skipped similar title: %s", article["title"])
            continue
        if looks_like_non_news(str(article["title"]), str(article["link"])):
            history.append(history_entry(article, time.time(), "non_news"))
            save_history(history)
            known_keys.add(key)
            LOG.info("Skipped non-news item: %s", article["title"])
            continue

        enrich_article(article)
        if not article.get("image"):
            history.append(history_entry(article, time.time(), "no_image"))
            save_history(history)
            known_keys.add(key)
            LOG.info("Skipped item without an image: %s", article["title"])
            continue

        is_news, duplicate, summary, poll = summarize_article(article, history, api_key)
        if not is_news:
            history.append(history_entry(article, time.time(), "non_news"))
            save_history(history)
            known_keys.add(key)
            LOG.info("AI rejected as non-news: %s", article["title"])
            continue
        if duplicate:
            history.append(history_entry(article, time.time(), "duplicate"))
            save_history(history)
            known_keys.add(key)
            LOG.info("Skipped duplicate: %s", article["title"])
            continue

        if poll:
            recent_polls = [
                item["poll"]
                for item in history
                if item.get("status") == "posted" and isinstance(item.get("poll"), dict)
            ]
            if any(polls_similar(poll, previous) for previous in recent_polls):
                LOG.info("Skipped repeated poll idea: %s", poll["question"])
                poll = None

        telegram_post(article, summary, token, channel)
        if poll:
            try:
                telegram_send_poll(poll, token, channel)
                LOG.info("Poll sent: %s", poll["question"])
            except RuntimeError as error:
                LOG.warning("Post published but poll was not sent: %s", error)
        history.append(history_entry(article, time.time(), "posted", summary, poll))
        save_history(history)
        LOG.info("Published: %s", article["title"])
        return
    LOG.info("No publishable football news found among %d candidates.", len(candidates))


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        run()
    except (RuntimeError, ValueError) as error:
        LOG.error("%s", error)
        raise SystemExit(1) from error
